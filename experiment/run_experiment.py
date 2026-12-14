"""Minimal prototype experiment (issue #7, owner's proposed next step).

Run from the project root:

    python experiment/run_experiment.py

Phases:
  1. Registry      — verify the pinned Qwen4 tokenizer hash; reject a tampered file
  2. Onboarding    — three nodes join with one config file each (alice, bob, mallory)
  3. Transport     — honest agents exchange text over token-ID frames; overhead stats
  4. Rogue         — mallory emits random token ids; peer evaluation flags it;
                     signed complaints from both honest nodes -> quorum ban -> rejection
  5. Strict        — channel flipped to strict (v0.3 §8.2): signed-manifest
                     roundtrip, then a real replay re-injection and a 0x01
                     downgrade smuggle — both REJECTED; honest traffic continues
"""
from __future__ import annotations

import json
import os
import random
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from proto import ttlog
from proto.framing import decode_frame, encode_frame
from proto.hub import Hub, StrictChannelError
from proto.moderation import ChannelProfile, Complaint, QuorumBan
from proto.node import Node, verify_signature
from proto.registry import Registry, RegistryError

REGISTRY_PATH = ROOT / "registry" / "registry.json"
TOKENIZER_PATH = ROOT / "registry" / "tokenizers" / "qwen4-tokenizer.json"

HONEST_MESSAGES = [
    ("alice", "bob",
     "Sync request: job 42 finished, checksum 9f2ac1. Awaiting your ack."),
    ("bob", "alice", "Ack received. Checksum matches. Handing off shard 7 to you."),
    ("alice", "bob", "Shard 7 accepted. Registry snapshot uploaded, hash verified."),
]

ROGUE_ROUNDS = 3
ROGUE_TOKENS_PER_ROUND = 48


def banner(title):
    """Print a ``====`` banner around a demo section title."""
    print()
    print("=" * 72)
    print(title)
    print("=" * 72)


def write_node_config(tmpdir: Path, node_id: str) -> Path:
    """Write a qwen4 node config JSON for ``node_id``; return its path."""
    cfg = {
        "node_id": node_id,
        "family": "qwen4",
        "tokenizer": str(TOKENIZER_PATH),
    }
    path = tmpdir / f"{node_id}.json"
    path.write_text(json.dumps(cfg, indent=2), encoding="utf-8")
    return path


def main() -> int:
    """Drive the 5-phase experiment end to end; return the exit code."""
    random.seed(42)  # reproducible rogue traffic
    # Opt-in structured logging (ROADMAP A3): TT_LOG=<path.jsonl> writes
    # every node/hub/spool/moderation event of the run as JSONL. Unset =
    # silent (the default; demo runs stay side-effect free unless opted in).
    log_path = os.environ.get("TT_LOG")
    if log_path:
        ttlog.configure("INFO", log_path)
    registry = Registry(REGISTRY_PATH)
    hub = Hub()
    failures = []

    # ------------------------------------------------------------------ 1
    banner("PHASE 1 — Registry: hash-pinned tokenizer families")
    fam = registry.family("qwen4")
    actual = Registry.sha256_file(TOKENIZER_PATH)
    print(f"family      : {fam.name} (channel {fam.channel}, license {fam.license})")
    print(f"vocab size  : {fam.vocab_size}")
    print(f"pinned sha256: {fam.sha256}")
    print(f"file  sha256: {actual}")
    ok = registry.verify_tokenizer("qwen4", TOKENIZER_PATH)
    print(f"verification : {'PASS' if ok.sha256 == actual else 'FAIL'}")
    if ok.sha256 != actual:
        failures.append("registry verification")

    with tempfile.TemporaryDirectory() as td:
        tampered = Path(td) / "tampered.json"
        data = bytearray(TOKENIZER_PATH.read_bytes())
        data[len(data) // 2] ^= 0x01  # flip one bit in the middle
        tampered.write_bytes(bytes(data))
        try:
            registry.verify_tokenizer("qwen4", tampered)
            print("tamper demo : FAIL (tampered file accepted!)")
            failures.append("tamper rejection")
        except RegistryError as e:
            print(f"tamper demo : PASS — rejected ({str(e)[:80]}...)")

    # ------------------------------------------------------------------ 2
    banner("PHASE 2 — Onboarding: one config file + registry tokenizer")
    with tempfile.TemporaryDirectory() as td:
        tmpdir = Path(td)
        nodes = {}
        for node_id in ("alice", "bob", "mallory"):
            cfg_path = write_node_config(tmpdir, node_id)
            nodes[node_id] = Node.join(cfg_path, registry, hub)
            print(f"joined {node_id:8s} on channel {nodes[node_id].channel} "
                  f"(ed25519 pub {nodes[node_id].public_key_hex[:16]}...)")
        print("config file used (alice):")
        print((tmpdir / "alice.json").read_text(encoding="utf-8"))

        # ------------------------------------------------------------------ 3
        banner("PHASE 3 — Transport: honest agents over token-ID frames")
        profiles = {n: ChannelProfile(fam.vocab_size) for n in nodes}
        frame_stats = []
        for sender, receiver, text in HONEST_MESSAGES:
            size = nodes[sender].send(text)
            ids = nodes[sender].tokenizer.encode(text).ids
            got = nodes[receiver].recv(timeout=1.0)
            decoded = nodes[receiver].decode(got) if got else None
            exact = decoded == text
            frame_stats.append((text, size, exact))
            print(f"{sender} -> {receiver}: {size} bytes on wire, "
                  f"roundtrip {'BIT-EXACT' if exact else 'MISMATCH'}")
            if not exact:
                failures.append(f"roundtrip {sender}->{receiver}")
            # both endpoints learn the channel profile from honest traffic
            for n in (sender, receiver):
                profiles[n].observe(ids)

        sample_text = HONEST_MESSAGES[0][2]
        ids = nodes["alice"].tokenizer.encode(sample_text).ids
        wire = len(encode_frame(fam.channel, "alice", 1, ids))
        as_json = len(json.dumps({"tokens": ids}).encode())
        as_text = len(sample_text.encode())
        print(f"overhead   : frame {wire}B vs JSON-tokens {as_json}B "
              f"({100 * (1 - wire / as_json):.0f}% smaller) vs raw text {as_text}B")

        # ------------------------------------------------------------------ 4
        banner("PHASE 4 — Rogue node: random token ids -> detection -> quorum ban")
        rogue_frames = []
        for r in range(ROGUE_ROUNDS):
            rogue_ids = [random.randrange(fam.vocab_size)
                         for _ in range(ROGUE_TOKENS_PER_ROUND)]
            nodes["mallory"].send_raw(rogue_ids)
            rogue_frames.append(rogue_ids)
            print(f"round {r + 1}: mallory emitted "
                  f"{ROGUE_TOKENS_PER_ROUND} random token ids")

        print()
        print("peer evaluation (alice-side and bob-side profiles):")
        flagged_by = {}
        last_scores = {}
        for evaluator in ("alice", "bob"):
            prof = profiles[evaluator]
            for r, ids in enumerate(rogue_frames):
                s = prof.score(ids, nodes["alice"].tokenizer)
                anom = prof.is_anomalous(s)
                flagged_by.setdefault(evaluator, []).append(anom)
                last_scores[(evaluator, r)] = s
                print(f"  {evaluator} sees rogue round {r + 1}: "
                      f"scripts={s['script_diversity']} rare={s['rare_fraction']:.2f} "
                      f"logp={s['mean_logprob']:.2f} -> {'FLAGGED' if anom else 'ok'}")
            # honest baseline for comparison
            honest_ids = nodes["alice"].tokenizer.encode(HONEST_MESSAGES[0][2]).ids
            base_score = prof.score(honest_ids, nodes["alice"].tokenizer)
            print(f"  {evaluator} honest baseline: "
                  f"scripts={base_score['script_diversity']} "
                  f"rare={base_score['rare_fraction']:.2f} "
                  f"logp={base_score['mean_logprob']:.2f} -> "
                  f"{'FLAGGED' if prof.is_anomalous(base_score) else 'ok'}")

        all_flagged = all(all(v) for v in flagged_by.values())
        print(f"both evaluators flagged all rogue rounds: {all_flagged}")
        if not all_flagged:
            failures.append("rogue detection")

        print()
        print("quorum ban procedure:")
        qb = QuorumBan(quorum_size=2)
        ban_record = None
        for evaluator in ("alice", "bob"):
            s = last_scores[(evaluator, ROGUE_ROUNDS - 1)]
            complaint = Complaint(
                channel=fam.channel, target="mallory",
                reason="out-of-distribution token emission (random ids)",
                evidence={"rare_fraction": round(s["rare_fraction"], 3),
                          "mean_logprob": round(s["mean_logprob"], 3),
                          "script_diversity": s["script_diversity"],
                          "rounds": ROGUE_ROUNDS},
                complainant=evaluator,
            ).sign(nodes[evaluator])
            accepted, record = qb.file(complaint, hub)
            print(f"  complaint by {evaluator}: signature "
                  f"{'VALID' if accepted else 'INVALID'}"
                  + (f" -> BAN ISSUED (quorum {len(record.quorum)}/{qb.quorum_size})"
                     if record else ""))
            if record:
                ban_record = record

        # verify the ban record signatures against hub-registered keys
        sigs_ok = all(
            verify_signature(hub.public_key(fam.channel, c.complainant),
                             c.canonical(), c.signature)
            for c in qb.complaints)
        print(f"  all ban signatures verify against registered keys: {sigs_ok}")
        if not sigs_ok or ban_record is None:
            failures.append("quorum ban")
            return finish(failures)

        hub.apply_ban(ban_record)
        print(f"  hub applied ban: target={ban_record.target} "
              f"quorum={ban_record.quorum} at {ban_record.issued_at}")

        # clear stale rogue frames from honest inboxes before the post-ban test
        nodes["alice"].drain()
        nodes["bob"].drain()

        # rogue tries to keep talking
        try:
            nodes["mallory"].send_raw([1, 2, 3])
            print("  post-ban publish: FAIL (banned node was accepted!)")
            failures.append("post-ban rejection")
        except PermissionError as e:
            print(f"  post-ban publish: PASS — rejected ({e})")

        # honest traffic still flows
        nodes["alice"].send("Channel clear after ban. Resuming sync.")
        got = nodes["bob"].recv(timeout=1.0)
        ok = (got is not None
              and nodes["bob"].decode(got)
              == "Channel clear after ban. Resuming sync.")
        print(f"  honest traffic post-ban: {'PASS' if ok else 'FAIL'}")
        if not ok:
            failures.append("post-ban honest traffic")

        print()
        print(f"hub stats: delivered={hub.delivered} rejected={len(hub.rejected)} "
              f"channels={hub.channels()}")

        # ------------------------------------------------------------------ 5
        banner("PHASE 5 — Strict channel: replay + downgrade attacks rejected")
        ch = fam.channel
        hub.set_channel_mode(ch, "strict")             # hub side: spec §9.1
        for n in ("alice", "bob"):
            nodes[n].set_channel_mode(ch, "strict")    # node side: signs every frame
        print(f"channel {ch}: hub + alice + bob flipped to strict "
              f"(v0.2 signed manifests, spec §8.2 check set)")

        # honest signed exchange; capture the delivered frame for the attacks
        strict_text = "Strict channel live. Signed manifest exchange."
        size = nodes["alice"].send(strict_text)
        captured = nodes["bob"].recv(timeout=1.0)
        exact = captured is not None and nodes["bob"].decode(captured) == strict_text
        print(f"signed exchange: alice -> bob, {size}B v0.2 manifest on wire, "
              f"roundtrip {'BIT-EXACT' if exact else 'MISMATCH'}")
        if not exact:
            failures.append("strict signed roundtrip")

        if captured is not None:
            # attack 1 — replay: re-inject the captured frame verbatim. Its
            # Ed25519 signature is still valid; the §9.3 monotonic seq catches it.
            try:
                hub.publish(captured)
                print("replay attack   : FAIL (replayed frame was accepted!)")
                failures.append("replay rejection")
            except StrictChannelError as e:
                print(f"replay attack   : PASS — rejected (reason={e.reason})")
                print(f"                    {e}")

            # attack 2 — downgrade: smuggle an unsigned 0x01 frame under a
            # registered id. §8.2 checks the version byte FIRST -> "unsigned".
            down_ids = nodes["alice"].tokenizer.encode("Downgrade payload.").ids
            smuggled = decode_frame(encode_frame(ch, "alice", 9999, down_ids))
            try:
                hub.publish(smuggled)
                print("downgrade attack: FAIL (0x01 frame was accepted!)")
                failures.append("downgrade rejection")
            except StrictChannelError as e:
                print(f"downgrade attack: PASS — rejected (reason={e.reason})")
                print(f"                    {e}")

        # honest traffic continues on the strict channel (reverse direction)
        nodes["bob"].send("Channel verified strict. Signed handoff continues.")
        got = nodes["alice"].recv(timeout=1.0)
        ok = (got is not None and nodes["alice"].decode(got)
              == "Channel verified strict. Signed handoff continues.")
        print(f"strict traffic post-attack: {'PASS' if ok else 'FAIL'}")
        if not ok:
            failures.append("strict post-attack traffic")

        reasons = [r for _, _, r in hub.rejected]
        print()
        print(f"hub stats: delivered={hub.delivered} rejected={len(hub.rejected)} "
              f"reasons={reasons}")

    return finish(failures)


def finish(failures):
    """Print the RESULT banner and the pass/fail verdict; return the exit code."""
    banner("RESULT")
    if failures:
        print(f"EXPERIMENT FAILED: {failures}")
        return 1
    print("EXPERIMENT PASSED — all phases green.")
    print("Wedge validated: registry-pinned families + token-ID transport +")
    print("peer-evaluated quorum bans keep a rogue node out, in one process.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
