"""S2 fuzz hardening — proto.framing.decode_frame only raises FrameError.

ROADMAP Phase S item S2 (acceptance, verbatim): "random byte mutations fed
to decode_frame may raise ONLY FrameError (no crashes, no hangs); fixed
seed; runtime < 10 s."

Method
------
* Seed corpus (``build_corpus``): valid wire frames only — the two v0.1
  golden hex frames pinned in test_framing_v2.py, ``encode_frame`` output
  over edge-shaped inputs (empty tokens, empty sender, multibyte UTF-8
  sender, wide channel/seq, 300-token run), and v0.2 signed-manifest frames
  (framing is signature-agnostic, so the DUMMY_SIG placeholder is
  legitimate input at this layer — same convention as test_framing_v2).
  Every corpus member is re-decoded at build time: mutations of an invalid
  base would prove nothing.
* Mutation operators: byte flip, truncate (0 allowed), extend, splice
  (tail swap with another corpus frame), duplicate (segment repeat). Each
  iteration applies 1-3 operators drawn uniformly.
* Contract: anything escaping ``decode_frame`` that is not a ``FrameError``
  fails the test, printing the offending bytes, operator trace, iteration
  index, and seed — a failure reproduces exactly (dedicated
  ``random.Random(SEED)``, no global RNG state).
* No hangs: every decode read is bounded by the input length (each
  ``read_varint`` consumes >= 1 byte or raises, and caps shift at 63 bits),
  so a finite buffer cannot loop forever. As a belt-and-braces pin, each
  fuzz loop also asserts a wall-clock budget of TIME_BUDGET_S (the roadmap
  acceptance number), so a regression that turns a crash into a slow burn
  still fails loudly.
* A pure-random buffer segment (``test_random_buffers_only_frame_error``)
  complements the corpus mutations: the prefix varies (none / TT / TT+version
  byte) so the version dispatch and both body parsers are exercised, not
  just the magic check.

History (cycle 224): the first draft of this fuzzer immediately caught a
real leak — a mutated sender carrying invalid UTF-8 raised
``UnicodeDecodeError`` from both decode paths instead of ``FrameError``
(~25% of single-flip mutations in a 20k probe). Fixed in the same commit:
``_read_sender`` converts the decode failure to ``FrameError``.
"""
import random
import sys
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from proto.framing import (FrameError, decode_frame, encode_frame,
                           encode_frame_v2)

SEED = 20261212            # fixed seed — S2 acceptance: reproducible fuzz
CORPUS_ROUNDS = 20_000     # mutation iterations over the seed corpus
RANDOM_ROUNDS = 5_000      # pure-random-buffer iterations (defense in depth)
TIME_BUDGET_S = 10.0       # S2 acceptance: fuzz runtime < 10 s
DUMMY_SIG = bytes(range(64))  # 64-byte placeholder (matches test_framing_v2)

# v0.1 golden wire bytes, pinned in test_framing_v2.py (pre-0x02 codec).
GOLDEN_V1_ALICE = bytes.fromhex("545401e90705616c6963650103eb4bf803fb40")
GOLDEN_V1_MIN = bytes.fromhex("54540101016e000101")


def build_corpus():
    """Valid wire frames the mutations are derived from.

    Returns a list of bytes; every member decodes cleanly (asserted here,
    so a future encode-side regression fails loudly before the fuzz runs).
    """
    corpus = [
        GOLDEN_V1_ALICE,
        GOLDEN_V1_MIN,
        encode_frame(1001, "alice", 7, [9707, 504, 8315, 0, 151642]),
        encode_frame(1, "n", 0, []),                        # empty tokens
        encode_frame(1005, "", 2**32 - 1, []),              # empty sender
        encode_frame(1002, "nöde-α", 3, [1, 2, 3]),         # UTF-8 sender
        encode_frame(1003, "sender", 0, list(range(300))),  # long token run
        encode_frame_v2(1001, "alice", 7, [9707, 504], DUMMY_SIG),
        encode_frame_v2(1004, "n", 0, [], bytes(64)),       # empty v0.2
    ]
    for frame in corpus:
        decode_frame(frame)  # sanity: base frames must be valid
    return corpus


def _op_flip(rng, data, other):
    """Replace one random byte with a random value."""
    if not data:
        return data
    b = bytearray(data)
    b[rng.randrange(len(b))] = rng.randrange(256)
    return bytes(b)


def _op_truncate(rng, data, other):
    """Cut the frame at a random length (0 allowed)."""
    return data[:rng.randrange(len(data) + 1)]


def _op_extend(rng, data, other):
    """Append 1-8 random bytes."""
    return data + bytes(rng.randrange(256)
                        for _ in range(rng.randint(1, 8)))


def _op_splice(rng, data, other):
    """Keep a random head of `data`, append a random tail of `other`."""
    if not data or not other:
        return data
    cut = rng.randrange(len(data))
    return data[:cut] + other[rng.randrange(len(other)):]


def _op_duplicate(rng, data, other):
    """Repeat a random segment 1-2 extra times in place."""
    if len(data) < 2:
        return data
    start = rng.randrange(len(data) - 1)
    end = rng.randrange(start + 1, len(data) + 1)
    seg = data[start:end]
    return data[:end] + seg * rng.randint(1, 2) + data[end:]


OPS = (_op_flip, _op_truncate, _op_extend, _op_splice, _op_duplicate)


def probe(data):
    """Classify one decode_frame call.

    Returns "ok" (decoded), "rejected" (FrameError — the contract), or the
    leaked exception instance (anything else — a test failure).
    """
    try:
        decode_frame(data)
        return "ok"
    except FrameError:
        return "rejected"
    except Exception as exc:  # the whole point of the fuzzer: catch leaks
        return exc


def _leak_report(leaks, seed):
    """Format the first few leaks for a readable assertion message."""
    lines = [
        f"  iter {i}: ops={ops} bytes={data!r}"
        f" -> {type(exc).__name__}: {exc}"
        for i, ops, data, exc in leaks[:5]
    ]
    return f"{len(leaks)} non-FrameError escapes (seed {seed}):\n" + "\n".join(lines)


class TestFuzzFraming(unittest.TestCase):
    """S2 acceptance: only FrameError escapes decode_frame under fuzz."""

    def setUp(self):
        self.corpus = build_corpus()

    def test_mutated_corpus_only_frame_error(self):
        """1-3 random operators per iteration over the valid-frame corpus."""
        rng = random.Random(SEED)
        leaks = []
        decoded = rejected = 0
        t0 = time.perf_counter()
        for i in range(CORPUS_ROUNDS):
            data = rng.choice(self.corpus)
            other = rng.choice(self.corpus)
            ops = []
            for _ in range(rng.randint(1, 3)):
                op = rng.choice(OPS)
                ops.append(op.__name__)
                data = op(rng, data, other)
            result = probe(data)
            if result == "ok":
                decoded += 1
            elif result == "rejected":
                rejected += 1
            else:
                leaks.append((i, ops, data, result))
        elapsed = time.perf_counter() - t0
        # Sanity floor: the fuzzer must actually exercise the reject path,
        # otherwise the contract check is vacuous.
        self.assertGreater(rejected, 0,
                           "fuzz produced no FrameError rejects — corpus/"
                           "operators are not reaching decode_frame")
        if leaks:
            self.fail(_leak_report(leaks, SEED))
        self.assertLess(elapsed, TIME_BUDGET_S,
                        f"fuzz loop took {elapsed:.1f}s "
                        f"(budget {TIME_BUDGET_S}s)")

    def test_random_buffers_only_frame_error(self):
        """Pure random buffers with varying TT/version prefixes.

        Corpus mutations bias toward plausible frames; this segment covers
        arbitrary bytes. Prefix variety (none / TT / TT+version) makes sure
        the version dispatch and both body parsers are exercised, not just
        the magic check.
        """
        rng = random.Random(SEED + 1)
        prefixes = (b"", b"TT", b"TT\x01", b"TT\x02")
        leaks = []
        rejected = 0
        t0 = time.perf_counter()
        for i in range(RANDOM_ROUNDS):
            data = prefixes[i % len(prefixes)] + bytes(
                rng.randrange(256) for _ in range(rng.randint(0, 64)))
            result = probe(data)
            if result == "rejected":
                rejected += 1
            elif result != "ok":
                leaks.append((i, ("random",), data, result))
        elapsed = time.perf_counter() - t0
        self.assertGreater(rejected, 0,
                           "random-buffer fuzz produced no FrameError rejects")
        if leaks:
            self.fail(_leak_report(leaks, SEED + 1))
        self.assertLess(elapsed, TIME_BUDGET_S,
                        f"random-buffer fuzz took {elapsed:.1f}s "
                        f"(budget {TIME_BUDGET_S}s)")


if __name__ == "__main__":
    unittest.main()
