"""Stage-1 networked-transport acceptance tests (issue #69, ROADMAP v3 Tier 1).

The Stage-1 exit gate (acceptance items 1-4, verbatim in #69) mapped onto
this module — every test drives REAL processes over REAL loopback sockets
(hub process via ``python -m proto.transport``, CLI processes via
``python -m proto.cli --hub``, chaos via ``bench/stage1/chaos_proxy.py``);
no mocks, no stubs (ROADMAP rule 4):

  * acceptance 1 — ``TestSignedExchangeCli``: >=2 REAL CLI processes
    exchange SIGNED v0.2 tokens through an independent hub process on a
    strict channel with zero loss (both directions, exact counts, no
    duplicates, canonical v0.2 sizes).
  * acceptance 2 — ``TestMidSessionHubRestart``: MID-SESSION hub
    kill/restart preserves FIFO order + exactly-once delivery (A1 contract
    over the wire: live frames never re-drain, the
    offline window drains byte-exact, the kill boundary fails loud, and
    retry-after-restart recovers). The A1 rejoin path is the documented
    one ("when a node joins, or rejoins after a hub restart" — spool.py);
    CLI processes cannot survive a hub kill by design (B3-(a): one join
    per connection, no auto-reconnect), so the mid-session client side is
    exercised at the HubClient level — real sockets, real hub processes,
    real spool — while cross-restart CLI delivery stays pinned by
    ``test_transport.py::test_frames_survive_a_full_hub_restart_via_spool``.
  * acceptance 3 — replay/unsigned/unregistered over the wire are pinned by
    B3-(a) (``test_transport.py::TestSecurityUnchanged``); this module adds
    ``TestSecurityOverSockets.test_tampered_signature_rejected_with_reason_over_the_wire``
    (reason ``bad_signature``, SPEC.md §8.2 step 3) and
    ``test_legacy_compat_window_and_mode_switches_over_the_wire`` (SPEC.md
    §10(3): legacy accepts 0x01 unchanged, strict accepts 0x02 only, no
    forced cutover).
  * Tier-1 chaos — ``TestChaosLossInjection``: seeded message-loss
    injection through a real proxy process; deliver-drops are DETECTABLE
    (§9.3 seq gaps, FIFO-on-arrival, zero duplicates) and the cursor-advance
    gap boundary is pinned honestly (delivery acks = backlog issue #70, not
    in the exit gate); publish-drops fail loud and in-place same-frame
    retry recovers (§9.3's high-water is monotonic per sender — a stale-seq
    retry after a newer acceptance is a replay by design).
  * acceptance 4 — the full suite (this module included) runs in the 3-OS CI
    matrix; the ttlog JSONL session evidence + restart table live in
    ``bench/stage1/RESULTS.md`` + ``bench/stage1/evidence/`` (collected by
    ``bench/stage1/collect.py``).

Tier 2 (>=2 real hosts) is [OWNER] — never blocks (rule 2); the runbook is
the same harness against provisioned hosts (audit the §9.2 network
join-rotation requirements at that point). Test scope is qwen4 (ARCH-9:
active test work uses the qwen4 family only).
"""
from __future__ import annotations

import json
import os
import queue
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import (
    Ed25519PrivateKey,
)

from proto.cli import EXIT_TIMEOUT
from proto.framing import (VERSION_V2, Frame, decode_frame, encode_frame,
                           encode_frame_v2, frame_v2_prefix)
from proto.hub import StrictChannelError
from proto.registry import Registry
from proto.transport import (READY_PREFIX, HubClient, TransportError,
                             frame_to_wire_hex, parse_hub_addr,
                             wire_hex_to_frame)

REPO = Path(__file__).resolve().parents[1]
QWEN4 = REPO / "registry" / "tokenizers" / "qwen4-tokenizer.json"
CHAOS_PROXY = REPO / "bench" / "stage1" / "chaos_proxy.py"
PROXY_READY = "chaos proxy listening on "
VOCAB = "ab" * 32          # synthetic vocab fingerprint for wire-level joins
CLI_TIMEOUT = 180          # generous: a CLI join loads the 13 MB qwen4 tokenizer
SIG_OVERHEAD = 65          # sig_len varint (1 B) + 64 B Ed25519 (SPEC.md §8.1)


# -- process helpers (real subprocesses, nothing stubbed) ----------------------

def start_hub(spool_dir=None):
    """Start a real hub process; return (proc, "HOST:PORT") after ready."""
    args = [sys.executable, "-m", "proto.transport", "--port", "0"]
    if spool_dir is not None:
        args += ["--spool-dir", str(spool_dir)]
    proc = subprocess.Popen(
        args, cwd=str(REPO), stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        text=True, encoding="utf-8",
        env={**os.environ, "PYTHONIOENCODING": "utf-8"},
    )
    line = proc.stdout.readline()
    if not line.startswith(READY_PREFIX):
        err = proc.stderr.read()
        proc.kill()
        raise RuntimeError(f"hub did not start: {line!r} / {err[:400]}")
    return proc, line.strip().split()[-1]


def stop_hub(proc):
    """Terminate a hub process (kill fallback); never raises."""
    if proc.poll() is None:
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=10)


def kill_hub(proc):
    """HARD-kill a hub process mid-session (the chaos kill); never raises."""
    if proc.poll() is None:
        proc.kill()
    try:
        proc.wait(timeout=10)
    except subprocess.TimeoutExpired:
        pass


def start_proxy(hub_addr, seed, drop_deliver_p=0.0, drop_publish_p=0.0,
                log_path=None):
    """Start a real chaos-proxy process; return (proc, "HOST:PORT")."""
    args = [sys.executable, str(CHAOS_PROXY), "--hub", hub_addr,
            "--seed", str(seed),
            "--drop-deliver-p", str(drop_deliver_p),
            "--drop-publish-p", str(drop_publish_p)]
    if log_path is not None:
        args += ["--log", str(log_path)]
    proc = subprocess.Popen(
        args, cwd=str(REPO), stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        text=True, encoding="utf-8",
        env={**os.environ, "PYTHONIOENCODING": "utf-8"},
    )
    line = proc.stdout.readline()
    if not line.startswith(PROXY_READY):
        err = proc.stderr.read()
        proc.kill()
        raise RuntimeError(f"chaos proxy did not start: {line!r} / {err[:400]}")
    return proc, line.strip().split()[-1]


def node_config(tmp_path, node_id):
    """Write a qwen4 node config; return its path (forward-slashed)."""
    cfg = {"node_id": node_id, "family": "qwen4", "tokenizer": str(QWEN4)}
    path = Path(tmp_path) / f"{node_id}.json"
    path.write_text(json.dumps(cfg), encoding="utf-8")
    return str(path).replace("\\", "/")


def run_cli_remote(hub_addr, commands, timeout=CLI_TIMEOUT):
    """Run ONE real CLI process in run mode; return (proc, envelopes)."""
    proc = subprocess.run(
        [sys.executable, "-m", "proto.cli", "--hub", hub_addr, "run",
         *commands],
        capture_output=True, text=True, encoding="utf-8", cwd=str(REPO),
        timeout=timeout, env={**os.environ, "PYTHONIOENCODING": "utf-8"},
    )
    lines = [json.loads(ln) for ln in proc.stdout.splitlines() if ln.strip()]
    return proc, lines


def envelope_for(lines, cmd):
    """Return the first envelope for cmd; fail the test if absent."""
    for obj in lines:
        if obj.get("cmd") == cmd:
            return obj
    raise AssertionError(f"no {cmd!r} envelope in {lines}")


class CliRepl:
    """One real CLI process in repl mode (piped stdin/stdout, JSONL)."""

    def __init__(self, hub_addr):
        """Spawn the CLI against hub_addr; start the stdout reader thread."""
        self.proc = subprocess.Popen(
            [sys.executable, "-m", "proto.cli", "--hub", hub_addr],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=subprocess.PIPE, text=True, encoding="utf-8",
            cwd=str(REPO),
            env={**os.environ, "PYTHONIOENCODING": "utf-8"},
        )
        self._lines = queue.Queue()
        self._reader = threading.Thread(target=self._pump_stdout, daemon=True)
        self._reader.start()

    def _pump_stdout(self):
        """Reader thread: stdout lines -> queue (None sentinel at EOF)."""
        try:
            for line in self.proc.stdout:
                self._lines.put(line)
        finally:
            self._lines.put(None)

    def command(self, line):
        """Write one command line to the CLI's stdin."""
        self.proc.stdin.write(line + "\n")
        self.proc.stdin.flush()

    def expect(self, cmd, timeout=CLI_TIMEOUT):
        """Read stdout until one JSON envelope for cmd arrives."""
        deadline = time.monotonic() + timeout
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError(f"no {cmd!r} envelope within {timeout}s")
            line = self._lines.get(timeout=remaining)
            if line is None:
                raise RuntimeError(
                    f"CLI process exited (rc={self.proc.poll()}) before "
                    f"{cmd!r} responded")
            line = line.strip()
            if not line:
                continue
            obj = json.loads(line)
            if obj.get("cmd") == cmd:
                return obj

    def finish(self, timeout=CLI_TIMEOUT):
        """Send exit, wait for the process; return (rc, stderr)."""
        self.command("exit")
        rc = self.proc.wait(timeout=timeout)
        return rc, self.proc.stderr.read()


def collect_until_quiet(q, quiet=1.5, hard=20.0):
    """Drain a queue until `quiet` seconds pass with no arrival (cap `hard`).

    Returns the list of items in arrival order. Used for receiver-side
    collection where the exact arrival count is the realization of a
    seeded chaos schedule (asserted against the proxy's drop log).
    """
    out = []
    start = time.monotonic()
    next_deadline = time.monotonic() + quiet
    while True:
        remaining = next_deadline - time.monotonic()
        if remaining <= 0 or (time.monotonic() - start) > hard:
            return out
        try:
            out.append(q.get(timeout=remaining))
        except queue.Empty:
            return out


def signed_frame(key, channel, sender, seq, tokens):
    """Return (frame, wire_hex) for one VALID v0.2 signed manifest.

    The signature covers the exact transmitted prefix (SPEC.md §8.2);
    ``wire_hex`` is the canonical wire encoding the hub/spool/peer all see.
    """
    wire = encode_frame_v2(channel, sender, seq, tokens,
                           key.sign(frame_v2_prefix(channel, sender,
                                                    seq, tokens)))
    return decode_frame(wire), wire.hex()


@pytest.fixture(scope="session")
def qwen4():
    """Load the pinned qwen4 tokenizer once for expected-token asserts."""
    from tokenizers import Tokenizer
    return Tokenizer.from_file(str(QWEN4))


class TestSignedExchangeCli:
    """Acceptance 1: >=2 REAL CLI processes, SIGNED tokens, zero loss."""

    def test_two_cli_processes_exchange_signed_tokens_through_the_hub_process(
            self, qwen4, tmp_path):
        """Strict channel 1002; two CLI processes; both directions; zero loss.

        The hub is an independent process; the channel is flipped to strict
        BEFORE the clients join, so the join-time mode sync (F-257-1) makes
        every CLI ``send`` a v0.2 signed manifest — the hub's §8.2 check
        set then enforces signing on the wire, and the accepted frames are
        exactly canonical-sized (prefix + 65 B).
        """
        hub_proc, addr = start_hub()          # no spool: live-exchange focus
        ctl = None
        alice = bob = None
        try:
            host, port = parse_hub_addr(addr)
            ctl = HubClient.connect(host, port)
            ctl.set_channel_mode(1002, "strict")
            assert ctl.channel_mode(1002) == "strict"
            vocab = Registry(REPO / "registry" / "registry.json").families()[
                "qwen4"].vocab_sha256

            bob = CliRepl(addr)
            alice = CliRepl(addr)
            pubs = {}
            for cli, node_id in ((bob, "cli-bob"), (alice, "cli-alice")):
                cli.command(f"join {node_config(tmp_path, node_id)}")
                j = cli.expect("join")
                assert j["ok"], j
                assert j["result"]["node_id"] == node_id
                assert j["result"]["channel"] == 1002
                pubs[node_id] = j["result"]["public_key"]

            # §9.4: the CLI join carried the registry fingerprint to the
            # hub process — the attestation record is queryable over the wire
            assert ctl.attest(1002, "cli-alice") == (pubs["cli-alice"], vocab)
            assert ctl.attest(1002, "cli-bob") == (pubs["cli-bob"], vocab)

            messages = [f"stage1 signed exchange message number {i}"
                        for i in range(1, 6)]
            expected_a = {}
            for i, msg in enumerate(messages, start=1):
                alice.command(f"send {msg}")
                s = alice.expect("send")
                assert s["ok"], s
                ids = qwen4.encode(msg).ids
                wire_len = len(frame_v2_prefix(1002, "cli-alice", i, ids))
                assert s["result"]["seq"] == i
                # v0.2 signed size EXACTLY: canonical prefix + sig_len + 64 B
                assert s["result"]["frame_bytes"] == wire_len + SIG_OVERHEAD
                expected_a[i] = (ids, wire_len + SIG_OVERHEAD)

            bob.command("recv 5 30")
            r = bob.expect("recv")
            assert r["ok"], r
            got = r["result"]["messages"]
            assert len(got) == 5, f"zero loss violated: {len(got)} != 5"
            for i, m in enumerate(got, start=1):
                ids, wire_len = expected_a[i]
                assert m["sender"] == "cli-alice"
                assert m["seq"] == i               # FIFO order intact
                assert m["tokens"] == ids          # token ids bit-exact
                assert m["text"] == messages[i - 1]
                assert m["frame_bytes"] == wire_len  # byte-identical size
            # no surplus: the next recv comes up empty (nothing duplicated)
            bob.command("recv 1 2")
            p = bob.expect("recv")
            assert p["ok"] is False                # empty wait -> timeout

            # the exchange runs BOTH ways, live, over the same hub process
            replies = [f"stage1 reply from bob {i}" for i in range(1, 4)]
            expected_b = {}
            for i, msg in enumerate(replies, start=1):
                bob.command(f"send {msg}")
                s = bob.expect("send")
                assert s["ok"], s
                ids = qwen4.encode(msg).ids
                assert s["result"]["seq"] == i
                expected_b[i] = (ids, len(frame_v2_prefix(
                    1002, "cli-bob", i, ids)) + SIG_OVERHEAD)
            alice.command("recv 3 30")
            r2 = alice.expect("recv")
            assert r2["ok"], r2
            got2 = r2["result"]["messages"]
            assert len(got2) == 3
            for i, m in enumerate(got2, start=1):
                ids, wire_len = expected_b[i]
                assert m["sender"] == "cli-bob"
                assert m["seq"] == i
                assert m["tokens"] == ids
                assert m["text"] == replies[i - 1]
                assert m["frame_bytes"] == wire_len

            # hub-side truth: 8 live deliveries, ZERO rejections, both subs
            st = ctl.call("status")
            assert st["delivered"] == 8
            assert st["rejected"] == []
            assert set(ctl.channels()[1002]) == {"cli-alice", "cli-bob"}

            rc_a, err_a = alice.finish()
            assert rc_a == 0, err_a
            rc_b, err_b = bob.finish()
            # the empty-surplus probe legitimately recorded a timeout exit
            assert rc_b == EXIT_TIMEOUT, err_b
        finally:
            for cli in (bob, alice):
                if cli is not None and cli.proc.poll() is None:
                    cli.proc.kill()
                    cli.proc.wait(timeout=10)
            if ctl is not None:
                ctl.close()
            stop_hub(hub_proc)


class TestMidSessionHubRestart:
    """Acceptance 2: mid-session hub kill/restart — A1 contract over the wire.

    Scenario (real processes, real sockets, real spool on disk; the
    deterministic shape deliberately avoids the documented dead-connection
    boundary — a subscriber whose connection died while its registration
    persists consumes live pushes; that delivery-ack gap is backlog #70):

      1. hub#1 (spool dir S), strict 1002; alice and bob join.
      2. alice publishes f1..f3 SIGNED — bob receives them LIVE, byte-exact;
         his cursor advances (what makes the later drain exactly-once, not
         a re-drain).
      3. hub#1 is HARD-KILLED mid-session (alice's connection is still up);
         her next call on the old connection fails LOUD (TransportError —
         the kill boundary is explicit, never silent).
      4. hub#2 starts over the SAME spool dir (a new independent process);
         strict is re-armed (mode state is hub memory — pinned as an
         observation, not a guarantee); alice rejoins under the same node
         identity (§9.2 re-registration) and publishes f4..f6 — bob is NOT
         subscribed on hub#2, so deliveries == 0 and the frames exist only
         in the spool.
      5. bob REJOINS -> the spool drains f4..f6 FIFO byte-exact and never
         re-drains f1..f3 (exactly-once). alice publishes f7 -> delivered
         live to bob, byte-exact.

    Exactly-once = live-delivered frames are never duplicated on rejoin,
    and offline-window frames are delivered exactly once (A1's cursor
    contract, spool.py; durability is OS-level append+flush).
    """

    def test_mid_session_hub_kill_restart_preserves_fifo_and_exactly_once(
            self, tmp_path):
        """Kill the hub mid-session; restart over the same spool; A1 holds."""
        spool = tmp_path / "spool"
        ka = Ed25519PrivateKey.generate()
        kb = Ed25519PrivateKey.generate()
        ka_hex = ka.public_key().public_bytes_raw().hex()
        kb_hex = kb.public_key().public_bytes_raw().hex()
        published = []          # (seq, wire_hex) in publish order f1..f7

        hub1, addr1 = start_hub(spool_dir=spool)
        hub2 = None
        a = b = a2 = b2 = ctl2 = None
        try:
            # -- phase 1: hub#1; live signed exchange f1..f3 --------------
            h1, p1 = parse_hub_addr(addr1)
            a = HubClient.connect(h1, p1)
            b = HubClient.connect(h1, p1)
            a.join("rs-alice", 1002, ka_hex, VOCAB)
            qb = b.join("rs-bob", 1002, kb_hex, VOCAB)
            a.set_channel_mode(1002, "strict")
            assert a.channel_mode(1002) == "strict"

            for seq, tokens in ((1, [11]), (2, [12]), (3, [13])):
                frame, wire = signed_frame(ka, 1002, "rs-alice", seq, tokens)
                assert a.publish(frame) == 1        # one live delivery
                published.append((seq, wire))
                got = qb.get(timeout=10)
                assert frame_to_wire_hex(got) == wire   # byte-exact

            # -- phase 2: MID-SESSION hard kill; old connections fail loud -
            kill_hub(hub1)
            with pytest.raises(TransportError):
                a.call("status", timeout=3)         # dead connection, loud
            a.close()
            b.close()                               # idempotent; both died
            a = b = None

            # -- phase 3: hub#2 over the SAME spool; strict re-armed -------
            hub2, addr2 = start_hub(spool_dir=spool)
            assert hub2.pid != hub1.pid             # a new process, really
            h2, p2 = parse_hub_addr(addr2)
            ctl2 = HubClient.connect(h2, p2)
            st1 = ctl2.call("status")
            # honest observation: channel modes are hub MEMORY — a restart
            # loses them; re-arming strict is the operator's job (SPEC.md §9.1)
            assert st1["modes"] == {}
            ctl2.set_channel_mode(1002, "strict")
            assert ctl2.channel_mode(1002) == "strict"

            a2 = HubClient.connect(h2, p2)
            a2.join("rs-alice", 1002, ka_hex, VOCAB)   # §9.2 re-registration
            assert collect_until_quiet(a2.inbox, quiet=1.0, hard=6.0) == []
            # (alice's own frames are excluded from drains; her cursor is
            #  already past them — nothing pending for rs-alice)

            for seq, tokens in ((4, [14]), (5, [15]), (6, [16])):
                frame, wire = signed_frame(ka, 1002, "rs-alice", seq, tokens)
                assert a2.publish(frame) == 0   # bob not subscribed on hub#2
                published.append((seq, wire))

            # -- phase 4: bob rejoins -> exactly-once drain of f4..f6 ------
            b2 = HubClient.connect(h2, p2)
            qb2 = b2.join("rs-bob", 1002, kb_hex, VOCAB)
            drained = collect_until_quiet(qb2, quiet=1.5, hard=20.0)
            assert len(drained) == 3, f"expected f4..f6, got {len(drained)}"
            for got, (seq, wire) in zip(drained, published[3:6]):
                assert frame_to_wire_hex(got) == wire   # byte-exact drain
                assert got.version == VERSION_V2 and got.signature
                assert got.sender == "rs-alice" and got.seq == seq
            # exactly-once: no f1..f3 redrain, nothing beyond f6 yet
            assert collect_until_quiet(qb2, quiet=1.0, hard=4.0) == []

            # -- phase 5: post-restart publish lands live (f7) -------------
            frame7, wire7 = signed_frame(ka, 1002, "rs-alice", 7, [17])
            assert a2.publish(frame7) == 1             # bob is back online
            published.append((7, wire7))
            got7 = qb2.get(timeout=10)
            assert frame_to_wire_hex(got7) == wire7
            assert collect_until_quiet(qb2, quiet=1.0, hard=4.0) == []

            # -- spool on-disk truth: 7 entries, exact bytes, cursors -----
            log_lines = (spool / "channel_1002.log").read_text(
                encoding="ascii").split()
            assert log_lines == [wire for _, wire in published]
            cursors = json.loads((spool / "channel_1002.cursors.json")
                                 .read_text(encoding="utf-8"))
            assert cursors["rs-bob"] == 6          # consumed through f7
            assert cursors["rs-alice"] == 6
            # hub#2 truth: only f7 was a live delivery; NOTHING rejected
            st2 = ctl2.call("status")
            assert st2["delivered"] == 1
            assert st2["rejected"] == []
        finally:
            for client in (a, b, a2, b2, ctl2):
                if client is not None:
                    client.close()
            stop_hub(hub1)
            if hub2 is not None:
                stop_hub(hub2)


class TestSecurityOverSockets:
    """Acceptance 3 additions: tampered signature + the §10 compat window.

    Replay/unsigned/unregistered over real sockets are already pinned by
    B3-(a) (``test_transport.py::TestSecurityUnchanged``); these two tests
    complete the gate: SPEC.md §8.2 step 3 (bad signature) and SPEC.md
    §10(3) ("legacy channels accept 0x01 unchanged; strict channels accept
    0x02 only. There is no forced cutover").
    """

    def test_tampered_signature_rejected_with_reason_over_the_wire(
            self, tmp_path):
        """Two tamper variants -> reason ``bad_signature`` survives the wire."""
        hub_proc, addr = start_hub(spool_dir=tmp_path / "spool")
        ctl = a = b = None
        try:
            host, port = parse_hub_addr(addr)
            ctl = HubClient.connect(host, port)
            ctl.set_channel_mode(1002, "strict")
            ka = Ed25519PrivateKey.generate()
            kb = Ed25519PrivateKey.generate()
            a = HubClient.connect(host, port)
            b = HubClient.connect(host, port)
            a.join("rs-tamper", 1002, ka.public_key().public_bytes_raw().hex(),
                   VOCAB)
            qb = b.join("rs-tamper-b", 1002,
                        kb.public_key().public_bytes_raw().hex(), VOCAB)

            # the valid baseline round-trips byte-exact first
            frame1, wire1 = signed_frame(ka, 1002, "rs-tamper", 1, [11])
            assert a.publish(frame1) == 1
            assert frame_to_wire_hex(qb.get(timeout=10)) == wire1

            # tamper 1: flip a byte INSIDE the signature (wire stays decodable)
            good_sig = ka.sign(frame_v2_prefix(1002, "rs-tamper", 2, [22]))
            bad_sig = bytearray(good_sig)
            bad_sig[0] ^= 0xFF
            frame2 = decode_frame(encode_frame_v2(1002, "rs-tamper", 2,
                                                  [22], bytes(bad_sig)))
            with pytest.raises(StrictChannelError) as e2:
                a.publish(frame2)
            assert e2.value.reason == "bad_signature"

            # tamper 2: content swap — tokens changed, stale signature kept
            # (the §8.2 verification base is the transmitted prefix)
            frame3, _ = signed_frame(ka, 1002, "rs-tamper", 3, [33])
            frame3.tokens = [999]
            with pytest.raises(StrictChannelError) as e3:
                a.publish(frame3)
            assert e3.value.reason == "bad_signature"

            # hub-side + client-side rejection records; nothing delivered,
            # nothing spooled (rejections precede spool append — §8.2 order)
            st = ctl.call("status")
            assert st["rejected"] == [["rs-tamper", 1002, "bad_signature"]] * 2
            assert len(a.rejected) == 2
            assert qb.empty()
            log_lines = (tmp_path / "spool" / "channel_1002.log").read_text(
                encoding="ascii").split()
            assert log_lines == [wire1]
        finally:
            for client in (a, b, ctl):
                if client is not None:
                    client.close()
            stop_hub(hub_proc)

    def test_legacy_compat_window_and_mode_switches_over_the_wire(
            self, tmp_path):
        """SPEC.md §10(3): legacy<->strict switching, reasons intact."""
        hub_proc, addr = start_hub(spool_dir=tmp_path / "spool")
        ctl = a = b = None
        try:
            host, port = parse_hub_addr(addr)
            ctl = HubClient.connect(host, port)
            assert ctl.channel_mode(1002) == "legacy"   # channels start legacy
            ka = Ed25519PrivateKey.generate()
            kb = Ed25519PrivateKey.generate()
            a = HubClient.connect(host, port)
            b = HubClient.connect(host, port)
            a.join("rs-legacy", 1002, ka.public_key().public_bytes_raw().hex(),
                   VOCAB)
            qb = b.join("rs-lb", 1002, kb.public_key().public_bytes_raw().hex())

            # legacy accepts 0x01 unchanged (§10(3)) AND routes 0x02 unverified
            f_v1 = Frame(channel=1002, sender="rs-legacy", seq=1, tokens=[42])
            wire_v1 = encode_frame(1002, "rs-legacy", 1, [42]).hex()
            assert a.publish(f_v1) == 1
            assert frame_to_wire_hex(qb.get(timeout=10)) == wire_v1
            frame2, wire2 = signed_frame(ka, 1002, "rs-legacy", 2, [43])
            assert a.publish(frame2) == 1
            assert frame_to_wire_hex(qb.get(timeout=10)) == wire2

            # flip to strict: 0x01 downgrades rejected, signed accepted
            ctl.set_channel_mode(1002, "strict")
            with pytest.raises(StrictChannelError) as eu:
                a.publish(Frame(channel=1002, sender="rs-legacy", seq=3,
                                tokens=[44]))
            assert eu.value.reason == "unsigned"
            frame4, wire4 = signed_frame(ka, 1002, "rs-legacy", 4, [45])
            assert a.publish(frame4) == 1
            assert frame_to_wire_hex(qb.get(timeout=10)) == wire4
            with pytest.raises(StrictChannelError) as er:
                a.publish(frame4)                      # replay of seq 4
            assert er.value.reason == "replay"

            # back to legacy: the window is symmetric — no forced cutover
            ctl.set_channel_mode(1002, "legacy")
            f_v5 = Frame(channel=1002, sender="rs-legacy", seq=5, tokens=[46])
            wire_v5 = encode_frame(1002, "rs-legacy", 5, [46]).hex()
            assert a.publish(f_v5) == 1
            assert frame_to_wire_hex(qb.get(timeout=10)) == wire_v5

            # rejections routed with reasons intact; spool holds the 4 accepts
            st = ctl.call("status")
            assert st["rejected"] == [["rs-legacy", 1002, "unsigned"],
                                      ["rs-legacy", 1002, "replay"]]
            log_lines = (tmp_path / "spool" / "channel_1002.log").read_text(
                encoding="ascii").split()
            assert log_lines == [wire_v1, wire2, wire4, wire_v5]
        finally:
            for client in (a, b, ctl):
                if client is not None:
                    client.close()
            stop_hub(hub_proc)


class TestClientLiveness:
    """F-257-2 (issue #69): a session idle beyond the connect timeout lives.

    ``HubClient.connect`` originally left the 10s connect timeout on the
    socket for the connection's lifetime: an idle reader thread killed
    itself with ``socket.timeout`` after 10 idle seconds, and every later
    call failed "connection closed" while the hub was perfectly healthy.
    The socket now goes blocking after the handshake (per-call response
    waits stay bounded by ``call()``'s own queue timeout); this test pins
    the liveness contract with a REAL idle window (10.5s > the 10s
    connect timeout) against a real hub process.
    """

    def test_idle_beyond_connect_timeout_stays_connected(self, tmp_path):
        """Idle 10.5s on a live transport connection, then call — alive."""
        hub_proc, addr = start_hub(spool_dir=tmp_path / "spool")
        try:
            host, port = parse_hub_addr(addr)
            c = HubClient.connect(host, port)
            time.sleep(10.5)                  # > the 10s connect timeout
            st = c.call("status", timeout=5)  # pre-fix: TransportError here
            assert st["spool"] is True
            c.close()
        finally:
            stop_hub(hub_proc)


class TestChaosLossInjection:
    """Tier-1 chaos: seeded message loss through a REAL proxy process.

    The hub, the clients and the proxy are three real processes on real
    loopback sockets. The proxy's realized drop schedule lands in its JSONL
    log; every assertion below is made against that realized log (not an
    assumed schedule), so the tests pin the CONTRACT under loss:

      * deliver-drops: what arrives is FIFO-ordered, duplicate-free, and the
        gaps are exactly the dropped frames — loss is DETECTABLE via §9.3
        seq gaps. The cursor-advance boundary is pinned honestly: a dropped
        deliver is NOT re-drained on rejoin (delivery acks = backlog #70).
      * publish-drops: the hub never saw the request, so the sender fails
        loud (timeout); an IN-PLACE same-seq retry (before any later seq is
        accepted) recovers, and nothing is spooled by the dropped attempt —
        §9.3's high-water mark is monotonic per sender, so retrying a stale
        seq after a newer acceptance is a replay by design; the test pins
        the in-place contract.
    """

    def test_chaos_deliver_drops_are_detectable_fifo_and_duplicate_free(
            self, tmp_path):
        """20 signed frames, seeded deliver drops; contract == realized log."""
        hub_proc, addr = start_hub(spool_dir=tmp_path / "spool")
        proxy_proc, proxy_addr = start_proxy(
            addr, seed=20261215, drop_deliver_p=0.35,
            log_path=tmp_path / "drops-deliver.jsonl")
        ctl = a = b = b2 = None
        try:
            host, port = parse_hub_addr(addr)
            ctl = HubClient.connect(host, port)
            ctl.set_channel_mode(1002, "strict")
            ka = Ed25519PrivateKey.generate()
            kb = Ed25519PrivateKey.generate()
            a = HubClient.connect(host, port)          # publisher: direct
            ph, pp = parse_hub_addr(proxy_addr)
            b = HubClient.connect(ph, pp)              # receiver: via chaos
            a.join("rs-ca", 1002, ka.public_key().public_bytes_raw().hex(),
                   VOCAB)
            qb = b.join("rs-cb", 1002, kb.public_key().public_bytes_raw().hex(),
                        VOCAB)

            wires = []
            for seq in range(1, 21):
                frame, wire = signed_frame(ka, 1002, "rs-ca", seq,
                                           [seq, seq * 3 + 1])
                assert a.publish(frame) == 1   # hub counts the live push
                wires.append(wire)

            received = collect_until_quiet(qb, quiet=1.5, hard=30.0)
            recv_hexes = [frame_to_wire_hex(f) for f in received]
            drop_log = [json.loads(ln)
                        for ln in (tmp_path / "drops-deliver.jsonl")
                        .read_text(encoding="utf-8").splitlines() if ln.strip()]
            drop_hexes = [e["frame_hex"] for e in drop_log
                          if e["dir"] == "hub->client" and e["kind"] == "deliver"]

            # accounting: every published frame is received OR dropped+logged
            assert len(drop_hexes) >= 1, "seeded schedule dropped nothing"
            assert len(recv_hexes) + len(drop_hexes) == 20
            assert set(recv_hexes) == set(wires) - set(drop_hexes)
            # FIFO preserved among arrivals; zero duplicates
            assert recv_hexes == [w for w in wires if w not in set(drop_hexes)]
            assert len(set(recv_hexes)) == len(recv_hexes)
            # gap detectability: missing seqs == dropped frames' seqs (§9.3)
            recv_seqs = {wire_hex_to_frame(h).seq for h in recv_hexes}
            drop_seqs = {wire_hex_to_frame(h).seq for h in drop_hexes}
            assert (set(range(1, 21)) - recv_seqs) == drop_seqs

            # honest boundary: the hub already advanced rs-cb's cursor past
            # the dropped delivers, so a rejoin does NOT re-drain them —
            # detection without recovery (delivery acks = backlog issue #70)
            b.close()
            b2 = HubClient.connect(ph, pp)
            b2.join("rs-cb", 1002, kb.public_key().public_bytes_raw().hex(),
                    VOCAB)
            assert collect_until_quiet(b2.inbox, quiet=1.5, hard=6.0) == []

            st = ctl.call("status")
            assert st["delivered"] == 20       # hub-side truth: all pushed
            assert st["rejected"] == []
        finally:
            for client in (a, b, b2, ctl):
                if client is not None:
                    client.close()
            if proxy_proc.poll() is None:
                proxy_proc.terminate()
                proxy_proc.wait(timeout=10)
            stop_hub(hub_proc)

    def test_chaos_publish_drop_fails_loud_and_same_frame_retry_recovers(
            self, tmp_path):
        """Dropped publish REQUESTS: loud failure, retry recovers, no trace."""
        hub_proc, addr = start_hub(spool_dir=tmp_path / "spool")
        proxy_proc, proxy_addr = start_proxy(
            addr, seed=9, drop_publish_p=0.5,
            log_path=tmp_path / "drops-publish.jsonl")
        ctl = a = b = None
        try:
            host, port = parse_hub_addr(addr)
            ctl = HubClient.connect(host, port)
            ctl.set_channel_mode(1002, "strict")
            ka = Ed25519PrivateKey.generate()
            kb = Ed25519PrivateKey.generate()
            ph, pp = parse_hub_addr(proxy_addr)
            a = HubClient.connect(ph, pp)               # publisher: via chaos
            b = HubClient.connect(host, port)           # receiver: direct
            a.join("rs-pa", 1002, ka.public_key().public_bytes_raw().hex(),
                   VOCAB)
            qb = b.join("rs-pb", 1002, kb.public_key().public_bytes_raw().hex(),
                        VOCAB)

            # IN-PLACE retry per frame: a dropped request is retried with the
            # SAME seq BEFORE the next seq is attempted. That ordering is the
            # contract: §9.3's high-water mark is monotonic per (channel,
            # sender), so retrying a stale seq AFTER a newer one was accepted
            # is a replay by design — the hub never saw the dropped request,
            # but it has moved on.
            succeeded, failed = [], []
            for seq in range(1, 9):
                frame, wire = signed_frame(ka, 1002, "rs-pa", seq, [seq * 13])
                result = None
                attempts = 0
                while result is None:
                    attempts += 1
                    assert attempts <= 8, f"seq {seq} exceeded the retry cap"
                    try:
                        result = a.call("publish", {"frame_hex": wire},
                                        timeout=2)
                    except TransportError:
                        continue   # request dropped: retry the SAME frame
                # StrictChannelError is never caught here — it would mean a
                # protocol surprise, and the test fails loud on it
                assert result["deliveries"] == 1
                succeeded.append(wire)
                if attempts > 1:
                    failed.append(wire)   # this frame realized >= 1 drop
            # the seeded schedule drops SOME requests (pinned by realization;
            # seed 9 realizes 5 dropped frames, worst recovery 4 retries)
            assert failed, "seeded publish-drop schedule dropped nothing"
            assert len(succeeded) == 8

            # the receiver (direct, deliver chaos OFF) got all 8 in publish
            # order — in-place retry + synchronous calls preserve FIFO
            arrived = collect_until_quiet(qb, quiet=1.5, hard=30.0)
            assert [frame_to_wire_hex(f) for f in arrived] == succeeded

            # dropped requests left NO trace: spool holds exactly the 8
            drop_log = [json.loads(ln)
                        for ln in (tmp_path / "drops-publish.jsonl")
                        .read_text(encoding="utf-8").splitlines()
                        if ln.strip()]
            dropped_hexes = {e["frame_hex"] for e in drop_log
                             if e["dir"] == "client->hub"
                             and e["kind"] == "publish"}
            assert set(failed) == dropped_hexes
            log_lines = (tmp_path / "spool" / "channel_1002.log").read_text(
                encoding="ascii").split()
            assert sorted(log_lines) == sorted(succeeded)
            assert len(log_lines) == 8
            st = ctl.call("status")
            assert st["delivered"] == 8
            assert st["rejected"] == []
        finally:
            for client in (a, b, ctl):
                if client is not None:
                    client.close()
            if proxy_proc.poll() is None:
                proxy_proc.terminate()
                proxy_proc.wait(timeout=10)
            stop_hub(hub_proc)
