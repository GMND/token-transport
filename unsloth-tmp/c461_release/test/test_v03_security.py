"""Tests for hub-side v0.3 enforcement — ROADMAP A5.3 (issue #17).

Spec pointers: §8.2 (verification order: version → registered key →
signature → seq), §9.1 (legacy vs auth channel modes), §9.2 (re-
registration replaces the key and resets the seq state), §9.3
(monotonic seq; replay/reorder rejected; gaps tolerated), §9.4
(join-time attestation record: the hub stores
``(channel, node_id) → (public_key_hex, vocab_sha256)`` — issue #39),
§10 (legacy compat window). ROADMAP acceptance: replay rejected, tampered
signature rejected, unsigned frame rejected in strict mode and accepted
in legacy mode — all over real encoded frames (real Ed25519 keys; real
wire bytes through encode_frame_v2/encode_frame → decode_frame →
hub.publish).

The lightweight fixtures register keys through the existing
``Hub.join(node_id, channel, public_key_hex)`` API — enforcement never
touches tokenizers, so no registry load is needed there.
TestStrictEndToEndNodes re-runs the acceptance set over two real
registry-joined Nodes on a strict channel. TestJoinTimeAttestation pins
the §9.4 record (issue #39): recorded at join + queryable, the
pin → registry → join → signature chain auditable over real wire, the
3-arg legacy join unchanged, and re-registration replacing the record.
"""
import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from proto.framing import (VERSION, VERSION_V2, decode_frame, encode_frame,
                           encode_frame_v2, frame_v2_prefix)
from proto.hub import BanRecord, Hub, StrictChannelError
from proto.node import Node, verify_signature
from proto.registry import Registry

ROOT = Path(__file__).resolve().parents[1]
REGISTRY = ROOT / "registry" / "registry.json"
TOKENIZER = ROOT / "registry" / "tokenizers" / "qwen3-tokenizer.json"
QWEN4_TOKENIZER = ROOT / "registry" / "tokenizers" / "qwen4-tokenizer.json"

CH = 1001  # qwen3 family channel (the lightweight fixtures never load it)


def make_key():
    return Ed25519PrivateKey.generate()


def pub_hex(key):
    return key.public_key().public_bytes_raw().hex()


def signed_wire(key, channel, sender, seq, tokens):
    """Real v0.2 wire bytes: sign the exact transmitted prefix, frame it."""
    prefix = frame_v2_prefix(channel, sender, seq, tokens)
    return encode_frame_v2(channel, sender, seq, tokens, key.sign(prefix))


def on_wire(wire):
    """Decode the wire bytes as node.send leaves them before publishing."""
    return decode_frame(wire)


class TestChannelModes(unittest.TestCase):
    def setUp(self):
        self.hub = Hub()

    def test_default_mode_is_legacy(self):
        """§10.1: channels start legacy — zero disruption, opt-in enforcement."""
        self.assertEqual(self.hub.channel_mode(CH), "legacy")

    def test_strict_and_auth_normalize_to_strict(self):
        self.hub.set_channel_mode(CH, "strict")
        self.assertEqual(self.hub.channel_mode(CH), "strict")
        self.hub.set_channel_mode(CH, "auth")   # spec §9.1 name
        self.assertEqual(self.hub.channel_mode(CH), "strict")

    def test_modes_are_per_channel(self):
        self.hub.set_channel_mode(CH, "strict")
        self.assertEqual(self.hub.channel_mode(CH + 1), "legacy")

    def test_unknown_mode_rejected_and_not_stuck(self):
        for bad in ("Strict", "turbo", "", None):
            with self.assertRaises(ValueError):
                self.hub.set_channel_mode(CH, bad)
        self.assertEqual(self.hub.channel_mode(CH), "legacy")


class _StrictFixture(unittest.TestCase):
    """Hub with one strict channel: alice registered (real key), bob subscribed."""

    def setUp(self):
        self.hub = Hub()
        self.alice_key = make_key()
        self.alice_pub = pub_hex(self.alice_key)
        self.hub.join("alice", CH, self.alice_pub)
        self.bob_q = self.hub.join("bob", CH, pub_hex(make_key()))
        self.hub.set_channel_mode(CH, "strict")

    def publish_signed(self, key, seq, tokens=(9707, 504), sender="alice"):
        wire = signed_wire(key, CH, sender, seq, list(tokens))
        self.hub.publish(on_wire(wire))
        return wire


class TestStrictAcceptsSigned(_StrictFixture):
    def test_signed_frame_delivered_and_verifies(self):
        wire = self.publish_signed(self.alice_key, 1)
        frame = self.bob_q.get(timeout=1.0)
        self.assertEqual(frame.version, VERSION_V2)
        self.assertEqual(frame.seq, 1)
        self.assertEqual(self.hub.delivered, 1)
        # receiver-side verification against the join-time registered key —
        # the same check the hub just ran (prefix rebuilt from the fields)
        prefix = frame_v2_prefix(frame.channel, frame.sender, frame.seq,
                                 frame.tokens)
        self.assertTrue(verify_signature(self.alice_pub, prefix,
                                         frame.signature.hex()))
        # and the accepted frame re-encodes to exactly the signed wire
        self.assertEqual(encode_frame_v2(frame.channel, frame.sender,
                                         frame.seq, frame.tokens,
                                         frame.signature), wire)

    def test_seq_gaps_tolerated(self):
        """§9.3 honest scoping: skipping seq values is a liveness oddity.

        Not a security break — only stale seq is rejected.
        """
        self.publish_signed(self.alice_key, 1)
        self.publish_signed(self.alice_key, 7)   # gap 2..6
        self.assertEqual(self.bob_q.qsize(), 2)


class TestStrictRejections(_StrictFixture):
    def test_unsigned_frame_rejected(self):
        """Acceptance (A5.3): an unsigned frame is rejected in strict mode."""
        wire = encode_frame(CH, "alice", 1, [9707, 504])
        with self.assertRaises(StrictChannelError) as ctx:
            self.hub.publish(on_wire(wire))
        self.assertEqual(ctx.exception.reason, "unsigned")
        self.assertEqual(self.hub.rejected[-1], ("alice", CH, "unsigned"))
        self.assertTrue(self.bob_q.empty())
        self.assertEqual(self.hub.delivered, 0)

    def test_tampered_signature_rejected(self):
        """Acceptance (A5.3): a tampered signature is rejected.

        Real wire, one flipped signature byte (XOR 0xFF: always a change,
        Cycle 37).
        """
        wire = signed_wire(self.alice_key, CH, "alice", 1, [9707, 504])
        tampered = bytearray(wire)
        tampered[-1] ^= 0xFF
        with self.assertRaises(StrictChannelError) as ctx:
            self.hub.publish(on_wire(bytes(tampered)))
        self.assertEqual(ctx.exception.reason, "bad_signature")
        self.assertEqual(self.hub.rejected[-1], ("alice", CH, "bad_signature"))
        self.assertTrue(self.bob_q.empty())

    def test_tampered_payload_rejected(self):
        """In-flight tamper: edits to tokens/seq cannot be re-signed.

        The rebuilt prefix no longer matches the signature.
        """
        wire = signed_wire(self.alice_key, CH, "alice", 1, [9707, 504])
        sig = wire[-64:]
        # tokens tampered, original signature kept
        with self.assertRaises(StrictChannelError) as ctx:
            self.hub.publish(on_wire(
                encode_frame_v2(CH, "alice", 1, [9707, 505], sig)))
        self.assertEqual(ctx.exception.reason, "bad_signature")
        # seq tampered, original signature kept
        with self.assertRaises(StrictChannelError) as ctx:
            self.hub.publish(on_wire(
                encode_frame_v2(CH, "alice", 2, [9707, 504], sig)))
        self.assertEqual(ctx.exception.reason, "bad_signature")
        self.assertEqual(self.hub.delivered, 0)

    def test_wrong_key_rejected(self):
        """T3/G1: a rogue with a VALID key of their own cannot impersonate.

        The signature binds the sender string to the registered key.
        """
        rogue_key = make_key()
        wire = signed_wire(rogue_key, CH, "alice", 1, [1])
        with self.assertRaises(StrictChannelError) as ctx:
            self.hub.publish(on_wire(wire))
        self.assertEqual(ctx.exception.reason, "bad_signature")
        self.assertTrue(self.bob_q.empty())

    def test_unregistered_sender_rejected(self):
        """§8.2 step 2: a signed frame from a never-joined sender is rejected.

        Registration via join(public_key_hex) is the gate for strict channels.
        """
        wire = signed_wire(make_key(), CH, "mallory", 1, [1])
        with self.assertRaises(StrictChannelError) as ctx:
            self.hub.publish(on_wire(wire))
        self.assertEqual(ctx.exception.reason, "unregistered")
        self.assertTrue(self.bob_q.empty())

    def test_replay_of_published_frame_rejected(self):
        """Acceptance (A5.3): a replayed frame is rejected in strict mode."""
        frame = on_wire(self.publish_signed(self.alice_key, 1))
        self.assertEqual(self.bob_q.qsize(), 1)      # first publish lands
        with self.assertRaises(StrictChannelError) as ctx:
            self.hub.publish(frame)                   # re-injection
        self.assertEqual(ctx.exception.reason, "replay")
        self.assertEqual(self.hub.rejected[-1], ("alice", CH, "replay"))
        self.assertEqual(self.bob_q.qsize(), 1)       # delivered exactly once

    def test_replay_of_captured_wire_rejected(self):
        """T4 capture-and-reinject: the same old seq fails monotonicity.

        Captured wire bytes, decoded and re-published.
        """
        wire = self.publish_signed(self.alice_key, 2, (10, 20, 30))
        with self.assertRaises(StrictChannelError) as ctx:
            self.hub.publish(on_wire(wire))
        self.assertEqual(ctx.exception.reason, "replay")

    def test_out_of_order_seq_rejected(self):
        """§9.3 reordering: a LOWER seq fails the same check, even signed.

        The rejection is the seq gate, not the key.
        """
        self.publish_signed(self.alice_key, 5)
        with self.assertRaises(StrictChannelError) as ctx:
            self.hub.publish(on_wire(
                signed_wire(self.alice_key, CH, "alice", 3, [1])))
        self.assertEqual(ctx.exception.reason, "replay")
        # the high-water mark did NOT move backwards: seq 6 still passes
        self.publish_signed(self.alice_key, 6)
        self.assertEqual(self.bob_q.qsize(), 2)

    def test_rejections_happen_before_the_spool(self):
        """Ordering contract (same as bans): rejections happen before the spool.

        A rejected frame never hits the channel log.
        """
        with tempfile.TemporaryDirectory() as td:
            hub = Hub(spool_dir=td)
            key = make_key()
            hub.join("alice", CH, pub_hex(key))
            hub.join("bob", CH, pub_hex(make_key()))
            hub.set_channel_mode(CH, "strict")
            hub.publish(on_wire(signed_wire(key, CH, "alice", 1, [1])))
            self.assertEqual(hub.spool.count(CH), 1)
            bad_frames = [
                on_wire(encode_frame(CH, "alice", 2, [2])),           # unsigned
                on_wire(signed_wire(key, CH, "alice", 1, [3])),       # replay
                on_wire(signed_wire(make_key(), CH, "alice", 9, [4])),  # wrong key
            ]
            for frame in bad_frames:
                with self.assertRaises(StrictChannelError):
                    hub.publish(frame)
            self.assertEqual(hub.spool.count(CH), 1)

    def test_ban_check_precedes_strict_checks(self):
        """Ban path unchanged (§8.2 step 4): rejections keep their original reason.

        A banned node's unsigned frame is rejected as "banned", not "unsigned".
        """
        self.hub.apply_ban(BanRecord(target="alice", channel=CH,
                                     reason="t", quorum=[], signatures=[]))
        with self.assertRaises(PermissionError):
            self.hub.publish(on_wire(encode_frame(CH, "alice", 9, [1])))
        self.assertEqual(self.hub.rejected[-1], ("alice", CH, "banned"))


class TestLegacyCompat(unittest.TestCase):
    """§10 compat window: legacy channels keep exact pre-A5.3 behavior."""

    def setUp(self):
        self.hub = Hub()
        self.key = make_key()
        self.hub.join("alice", CH, pub_hex(self.key))
        self.bob_q = self.hub.join("bob", CH, pub_hex(make_key()))
        # channel stays in the default "legacy" mode

    def test_unsigned_frame_accepted_in_legacy(self):
        """Acceptance (A5.3): strict-mode rejections route fine in legacy mode.

        The unsigned frame rejected in strict mode is accepted here.
        """
        self.hub.publish(on_wire(encode_frame(CH, "alice", 1, [9707, 504])))
        frame = self.bob_q.get(timeout=1.0)
        self.assertEqual(frame.version, VERSION)
        self.assertEqual(self.hub.delivered, 1)

    def test_legacy_routes_signed_frames_unverified(self):
        """§9.1/§10.3: the version byte is the discriminator — legacy routes 0x02.

        Legacy channels route 0x02 frames with NO verification and NO seq
        check (enforcement is strict-only; existing deployments keep working
        during the compat window).
        """
        wire = signed_wire(self.key, CH, "alice", 7, [1])
        self.hub.publish(on_wire(wire))
        self.hub.publish(on_wire(wire))       # replay: still accepted on legacy
        self.assertEqual(self.bob_q.qsize(), 2)
        # no seq state was built on the legacy channel
        self.assertNotIn(("alice", CH), self.hub._last_seq)


class TestRejoinResetsSeqState(_StrictFixture):
    def test_rejoin_rotates_key_and_resets_seq(self):
        """§9.2: a successful re-registration replaces the key and resets the seq state.

        A new key is a new session (prototype restart semantics: fresh
        keypair, seq back at 1).
        """
        self.publish_signed(self.alice_key, 1)
        self.publish_signed(self.alice_key, 2)
        new_key = make_key()
        self.hub.join("alice", CH, pub_hex(new_key))   # restart: fresh keypair
        self.assertEqual(self.hub.public_key(CH, "alice"), pub_hex(new_key))
        # new session: seq 1 is accepted again (the old high-water mark is gone)
        self.hub.publish(on_wire(signed_wire(new_key, CH, "alice", 1, [5])))
        # the OLD key is dead: a frame signed with it no longer verifies
        with self.assertRaises(StrictChannelError) as ctx:
            self.hub.publish(on_wire(
                signed_wire(self.alice_key, CH, "alice", 3, [6])))
        self.assertEqual(ctx.exception.reason, "bad_signature")
        self.assertEqual(self.bob_q.qsize(), 3)   # 2 old-session + 1 new-session


class TestSpoolPreservesV2Wire(unittest.TestCase):
    """A5.3 MUST-FIX: the spool re-encode keeps version + signature.

    A drained signed manifest is bit-exact after a hub restart.
    """

    def test_spool_roundtrip_bit_exact(self):
        with tempfile.TemporaryDirectory() as td:
            hub1 = Hub(spool_dir=td)
            key = make_key()
            hub1.join("alice", CH, pub_hex(key))
            hub1.set_channel_mode(CH, "strict")
            # bob is OFFLINE: the only path to him is the spool drain
            wire = signed_wire(key, CH, "alice", 1, [9707, 504, 8315])
            hub1.publish(on_wire(wire))
            self.assertEqual(hub1.spool.count(CH), 1)
            # hub instance destroyed; fresh Hub over the same spool dir
            hub2 = Hub(spool_dir=td)
            bob_q = hub2.join("bob", CH, pub_hex(make_key()))
            frame = bob_q.get(timeout=1.0)
            self.assertEqual(frame.version, VERSION_V2)
            self.assertEqual(frame.signature, wire[-64:])
            self.assertEqual(frame.tokens, [9707, 504, 8315])
            self.assertEqual(frame.seq, 1)
            # bit-exact: re-encoding the drained frame reproduces the wire
            self.assertEqual(encode_frame_v2(frame.channel, frame.sender,
                                             frame.seq, frame.tokens,
                                             frame.signature), wire)
            # and the manifest still verifies against the ORIGINAL key that
            # signed it (enforcement ran at publish time on hub1; the drain
            # does not re-enforce — §9.3 restart semantics rotate keys per
            # session, so re-verification at drain would need §9.2 identity
            # persistence, a named future increment)
            prefix = frame_v2_prefix(frame.channel, frame.sender,
                                     frame.seq, frame.tokens)
            self.assertTrue(verify_signature(pub_hex(key), prefix,
                                             frame.signature.hex()))


class TestStrictEndToEndNodes(unittest.TestCase):
    """Composition proof over the real stack: two registry-joined Nodes.

    Strict channel — real tokenizers, real joins, real wire.
    """

    def setUp(self):
        self.registry = Registry(REGISTRY)
        self.hub = Hub()
        self._td = tempfile.TemporaryDirectory()
        self.td = Path(self._td.name)
        self.alice = self._make_node("alice")
        self.bob = self._make_node("bob")
        for n in (self.alice, self.bob):
            n.set_channel_mode(n.channel, "strict")
        # the §10.2 migration is an OPERATOR step on the hub side too:
        # node-side signing without hub-side enforcement proves nothing
        self.hub.set_channel_mode(self.alice.channel, "strict")

    def _make_node(self, node_id):
        cfg = {"node_id": node_id, "family": "qwen3",
               "tokenizer": str(TOKENIZER)}
        path = Path(self.td) / f"{node_id}.json"
        path.write_text(json.dumps(cfg), encoding="utf-8")
        return Node.join(path, self.registry, self.hub)

    def tearDown(self):
        self._td.cleanup()

    def test_strict_send_recv_real_nodes(self):
        text = "Strict-channel handshake: signed manifest, end to end."
        self.alice.send(text)
        frame = self.bob.recv(timeout=2.0)
        self.assertIsNotNone(frame)
        self.assertEqual(frame.version, VERSION_V2)
        self.assertEqual(self.bob.decode(frame), text)
        key = self.hub.public_key(frame.channel, frame.sender)
        prefix = frame_v2_prefix(frame.channel, frame.sender,
                                 frame.seq, frame.tokens)
        self.assertTrue(verify_signature(key, prefix, frame.signature.hex()))

    def test_downgrade_to_0x01_rejected_on_strict_channel(self):
        """Downgrade attempt: a 0x01 frame claiming alice's id is rejected.

        Unsigned — the version byte is the discriminator.
        """
        rogue = on_wire(encode_frame(self.alice.channel, "alice", 99, [1]))
        with self.assertRaises(StrictChannelError) as ctx:
            self.hub.publish(rogue)
        self.assertEqual(ctx.exception.reason, "unsigned")
        self.assertTrue(self.bob.inbox.empty())


class TestJoinTimeAttestation(unittest.TestCase):
    """Spec v0.3 §9.4 — the join-time attestation record (issue #39).

    The hub records ``(channel, node_id) → (public_key_hex,
    vocab_sha256)`` at every registration, so the frame-trust chain is
    explicit and auditable from hub state alone: pinned file (sha256) →
    registry entry (vocab_sha256, channel) → join-time key registration →
    per-frame signature. Real-node tests join through ``Node.join`` on
    the qwen4 family (ARCH-9 test scope); hub-level tests use the
    lightweight key API with synthetic fingerprints.
    """

    def setUp(self):
        self.registry = Registry(REGISTRY)
        self.hub = Hub()
        self._td = tempfile.TemporaryDirectory()
        self.td = Path(self._td.name)

    def tearDown(self):
        self._td.cleanup()

    def _make_qwen4_node(self, node_id):
        cfg = {"node_id": node_id, "family": "qwen4",
               "tokenizer": str(QWEN4_TOKENIZER)}
        path = Path(self.td) / f"{node_id}.json"
        path.write_text(json.dumps(cfg), encoding="utf-8")
        return Node.join(path, self.registry, self.hub)

    def test_recorded_at_join_and_queryable(self):
        """§9.4: a registry join stores the family fingerprint in the record."""
        node = self._make_qwen4_node("alice")
        fam = self.registry.family("qwen4")
        record = self.hub.attestation(fam.channel, "alice")
        self.assertEqual(record, (node.public_key_hex, fam.vocab_sha256))
        # the record's fingerprint IS the registry entry's (§2.2)
        self.assertEqual(len(record[1]), 64)
        # unjoined pairs have no record
        self.assertIsNone(self.hub.attestation(fam.channel, "ghost"))

    def test_chain_pinned_file_to_signature_auditable(self):
        """The §9.4 chain is explicit end-to-end over real wire bytes.

        pinned file (sha256) → registry entry (vocab_sha256, channel) →
        join-time record → per-frame signature: every link checked from
        hub state + the received frame.
        """
        alice = self._make_qwen4_node("alice")
        bob = self._make_qwen4_node("bob")
        for n in (alice, bob):
            n.set_channel_mode(n.channel, "strict")
        self.hub.set_channel_mode(alice.channel, "strict")
        alice.send("attestation chain probe")
        frame = bob.recv(timeout=2.0)
        self.assertIsNotNone(frame)
        # 1. pinned file — the registry pin is the hash of the presented file
        fam = self.registry.family("qwen4")
        self.assertEqual(fam.sha256, Registry.sha256_file(QWEN4_TOKENIZER))
        # 2. registry entry — the channel fixes the shard/vocab
        self.assertEqual(fam.channel, frame.channel)
        # 3. join-time registration — the sender's attestation record
        record = self.hub.attestation(frame.channel, frame.sender)
        self.assertEqual(record[0],
                         self.hub.public_key(frame.channel, frame.sender))
        self.assertEqual(record[1], fam.vocab_sha256)
        # 4. per-frame signature — verifies against the ATTESTED key
        prefix = frame_v2_prefix(frame.channel, frame.sender, frame.seq,
                                 frame.tokens)
        self.assertTrue(verify_signature(record[0], prefix,
                                         frame.signature.hex()))

    def test_legacy_three_arg_join_unchanged(self):
        """3-arg joins (pre-§9.4 callers) keep exact behavior; vocab is None."""
        key = make_key()
        self.hub.join("listener", CH, pub_hex(make_key()))
        self.hub.join("legacy-node", CH, pub_hex(key))
        self.assertEqual(self.hub.public_key(CH, "legacy-node"), pub_hex(key))
        self.assertEqual(self.hub.attestation(CH, "legacy-node"),
                         (pub_hex(key), None))
        self.hub.set_channel_mode(CH, "strict")
        # enforcement still runs over the 3-arg registration: a valid signed
        # frame passes, an unsigned 0x01 frame is rejected
        self.assertEqual(
            self.hub.publish(
                on_wire(signed_wire(key, CH, "legacy-node", 1, [7]))), 1)
        with self.assertRaises(StrictChannelError) as ctx:
            self.hub.publish(on_wire(encode_frame(CH, "legacy-node", 2, [8])))
        self.assertEqual(ctx.exception.reason, "unsigned")

    def test_rejoin_replaces_attestation_record(self):
        """§9.2: re-registration replaces the record (new key = new session)."""
        key1, key2 = make_key(), make_key()
        self.hub.join("alice", CH, pub_hex(key1), "b" * 64)
        self.hub.join("alice", CH, pub_hex(key2), "c" * 64)
        record = self.hub.attestation(CH, "alice")
        self.assertEqual(record, (pub_hex(key2), "c" * 64))
        self.assertEqual(self.hub.public_key(CH, "alice"), pub_hex(key2))


if __name__ == "__main__":
    unittest.main()
