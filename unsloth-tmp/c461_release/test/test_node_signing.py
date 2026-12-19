"""Tests for proto.node signing — ROADMAP A5.2 (issue #17).

Spec pointers: spec/v0.3.md section 2.2 (signature base = the exact
transmitted prefix; verification order) and section 3.1 (channel modes).
ROADMAP acceptance: sign/verify roundtrip + failure-case tests. Everything
here runs the real path: real Ed25519 identity keys from Node.join, the
real registry-pinned qwen3 tokenizer, a real Hub, real wire bytes.

Hub-side enforcement (replay rejection, unsigned-frame rejection on
strict channels) is ROADMAP A5.3; this file pins the NODE side:
sign_frame(prefix), the signed send path (explicit signed=True and
automatic signing on strict-mode channels), and that the signature base
equals the prefix actually transmitted (byte-identity pins against
encode_frame_v2 output and a raw wire-level decode).
"""
import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from proto.framing import (SIG_LEN, VERSION, VERSION_V2, decode_frame,
                           encode_frame, encode_frame_v2, frame_v2_prefix)
from proto.hub import Hub
from proto.node import Node, verify_signature
from proto.registry import Registry

ROOT = Path(__file__).resolve().parents[1]
REGISTRY = ROOT / "registry" / "registry.json"
TOKENIZER = ROOT / "registry" / "tokenizers" / "qwen3-tokenizer.json"


def make_node(hub, registry, node_id, td):
    cfg = {"node_id": node_id, "family": "qwen3", "tokenizer": str(TOKENIZER)}
    path = Path(td) / f"{node_id}.json"
    path.write_text(json.dumps(cfg), encoding="utf-8")
    return Node.join(path, registry, hub)


def verify_received(frame, hub):
    """Mirror what the A5.3 hub verifier does, as a true wire-level check.

    Key from the join-time registration; prefix rebuilt from the received
    frame's fields. The rebuild is byte-identical to the transmitted prefix
    (canonical varints; pinned in TestSignatureBaseIsTransmittedPrefix).
    """
    key = hub.public_key(frame.channel, frame.sender)
    prefix = frame_v2_prefix(frame.channel, frame.sender, frame.seq, frame.tokens)
    return verify_signature(key, prefix, frame.signature.hex())


class _NodeTestCase(unittest.TestCase):
    def setUp(self):
        self.registry = Registry(REGISTRY)
        self.hub = Hub()
        self._td = tempfile.TemporaryDirectory()
        self.td = Path(self._td.name)
        self.alice = make_node(self.hub, self.registry, "alice", self.td)

    def tearDown(self):
        self._td.cleanup()


class TestSignFrame(_NodeTestCase):
    def test_sign_frame_roundtrip_real_ed25519(self):
        """A5.2 acceptance: sign/verify roundtrip with the join-time key."""
        prefix = frame_v2_prefix(1001, "alice", 1, [9707, 504, 8315])
        sig_hex = self.alice.sign_frame(prefix)
        self.assertIsInstance(sig_hex, str)
        self.assertEqual(len(sig_hex), 2 * SIG_LEN)  # 64 bytes as hex
        self.assertTrue(verify_signature(self.alice.public_key_hex, prefix, sig_hex))

    def test_sign_frame_reuses_identity_sign(self):
        """sign_frame(prefix) is exactly sign(prefix) — one key, one path."""
        prefix = frame_v2_prefix(1001, "alice", 2, [1])
        self.assertEqual(self.alice.sign_frame(prefix), self.alice.sign(prefix))

    def test_sign_frame_rejects_str(self):
        with self.assertRaises(TypeError):
            self.alice.sign_frame("not bytes")


class TestChannelModes(_NodeTestCase):
    def test_default_mode_is_legacy(self):
        self.assertEqual(self.alice.channel_mode(1001), "legacy")

    def test_set_channel_mode_strict_auth_alias_legacy(self):
        """'auth' (spec v0.3 §3.1) and 'strict' (ROADMAP A5.3) normalize to strict."""
        self.alice.set_channel_mode(1001, "strict")
        self.assertEqual(self.alice.channel_mode(1001), "strict")
        self.alice.set_channel_mode(1002, "auth")
        self.assertEqual(self.alice.channel_mode(1002), "strict")
        self.alice.set_channel_mode(1001, "legacy")
        self.assertEqual(self.alice.channel_mode(1001), "legacy")

    def test_set_channel_mode_rejects_unknown(self):
        with self.assertRaises(ValueError):
            self.alice.set_channel_mode(1001, "turbo")

    def test_mode_is_per_channel(self):
        self.alice.set_channel_mode(1001, "strict")
        self.assertEqual(self.alice.channel_mode(1002), "legacy")

    def test_strict_channel_signs_every_frame(self):
        """A5.2 acceptance: strict-mode channels sign every frame.

        Mixed text/raw sends on a strict channel all land as verifiable
        v0.2 manifests, in order, with monotonic seq.
        """
        bob = make_node(self.hub, self.registry, "bob", self.td)
        self.alice.set_channel_mode(1001, "strict")
        for i in range(5):
            if i % 2:
                self.alice.send_raw([9707 + i], channel=1001)
            else:
                self.alice.send(f"strict frame {i}", channel=1001)
        frames = bob.drain()
        self.assertEqual(len(frames), 5)
        self.assertEqual([f.seq for f in frames], [1, 2, 3, 4, 5])
        for f in frames:
            self.assertEqual(f.version, VERSION_V2)
            self.assertEqual(len(f.signature), SIG_LEN)
            self.assertTrue(verify_received(f, self.hub))


class TestSignedSendPath(_NodeTestCase):
    def setUp(self):
        super().setUp()
        self.bob = make_node(self.hub, self.registry, "bob", self.td)

    def test_send_signed_end_to_end(self):
        """signed=True over the real hub: v0.2 on the wire, payload intact.

        The real signature verifies against the join-time registered key.
        """
        size = self.alice.send("signed hello", signed=True)
        frame = self.bob.recv(timeout=1.0)
        self.assertIsNotNone(frame)
        self.assertEqual(frame.version, VERSION_V2)
        self.assertEqual(len(frame.signature), SIG_LEN)
        ids = self.alice.tokenizer.encode("signed hello").ids
        self.assertEqual(size, len(encode_frame(1001, "alice", 1, ids)) + 65)
        self.assertTrue(verify_received(frame, self.hub))
        self.assertEqual(self.bob.decode(frame), "signed hello")

    def test_send_raw_signed_end_to_end(self):
        size = self.alice.send_raw([9707, 504], signed=True)
        frame = self.bob.recv(timeout=1.0)
        self.assertEqual(frame.version, VERSION_V2)
        self.assertEqual(frame.tokens, [9707, 504])
        self.assertEqual(size, len(encode_frame(1001, "alice", 1, [9707, 504])) + 65)
        self.assertTrue(verify_received(frame, self.hub))

    def test_unsigned_default_unchanged(self):
        """Default stays v0.1: existing behaviour, existing tests, wire."""
        self.alice.send("legacy hello")
        frame = self.bob.recv(timeout=1.0)
        self.assertEqual(frame.version, VERSION)
        self.assertEqual(frame.signature, b"")

    def test_signed_and_unsigned_mix_on_legacy_channel(self):
        """A legacy channel may carry both frame versions; each still verifies.

        The mix a compat window looks like (spec v0.3 s10).
        """
        self.alice.send("one")                    # v0.1
        self.alice.send("two", signed=True)       # v0.2 explicit
        self.alice.send_raw([7], signed=True)     # v0.2 explicit
        self.alice.send("three")                  # v0.1
        frames = self.bob.drain()
        self.assertEqual([f.version for f in frames],
                         [VERSION, VERSION_V2, VERSION_V2, VERSION])
        for f in frames:
            if f.version == VERSION_V2:
                self.assertTrue(verify_received(f, self.hub))


class TestSignatureBaseIsTransmittedPrefix(unittest.TestCase):
    """The bytes sign_frame signs must BE the bytes on the wire."""

    def test_prefix_plus_tail_equals_encoder_output(self):
        tokens = [9707, 504, 8315, 0, 151642]
        prefix = frame_v2_prefix(1001, "alice", 7, tokens)
        sig = bytes(range(64))  # layout pin; signature content irrelevant here
        wire = encode_frame_v2(1001, "alice", 7, tokens, sig)
        self.assertEqual(wire[:len(prefix)], prefix)
        self.assertEqual(wire[len(prefix)], SIG_LEN)
        self.assertEqual(wire[len(prefix) + 1:], sig)
        # the prefix is the v0.1 layout with only the version byte changed
        v1 = encode_frame(1001, "alice", 7, tokens)
        self.assertEqual(prefix, v1[:2] + bytes([VERSION_V2]) + v1[3:])

    def test_receiver_side_rebuild_matches_wire(self):
        """Raw wire-level check on a real signed frame.

        Decode, rebuild the prefix from the decoded fields, compare against
        the transmitted prefix, verify with the real public key.
        """
        key = Ed25519PrivateKey.generate()
        pub = key.public_key().public_bytes_raw().hex()
        tokens = [9707, 504, 8315, 0, 151642]
        prefix = frame_v2_prefix(1001, "alice", 9, tokens)
        sig = key.sign(prefix).hex()
        wire = encode_frame_v2(1001, "alice", 9, tokens, bytes.fromhex(sig))
        decoded = decode_frame(wire)
        rebuilt = frame_v2_prefix(decoded.channel, decoded.sender,
                                  decoded.seq, decoded.tokens)
        self.assertEqual(rebuilt, wire[:len(wire) - 65])  # == transmitted prefix
        self.assertTrue(verify_signature(pub, rebuilt, decoded.signature.hex()))


class TestFailureCases(_NodeTestCase):
    """A5.2 acceptance: failure-case tests (real crypto, real bytes)."""

    def setUp(self):
        super().setUp()
        self.bob = make_node(self.hub, self.registry, "bob", self.td)

    def test_tampered_prefix_fails(self):
        prefix = frame_v2_prefix(1001, "alice", 1, [9707, 504])
        sig = self.alice.sign_frame(prefix)
        tampered = bytearray(prefix)
        tampered[-1] ^= 0xFF  # XOR guarantees a difference (Cycle 37 lesson)
        self.assertFalse(verify_signature(self.alice.public_key_hex,
                                          bytes(tampered), sig))

    def test_tampered_signature_fails(self):
        prefix = frame_v2_prefix(1001, "alice", 1, [9707, 504])
        sig = bytearray(bytes.fromhex(self.alice.sign_frame(prefix)))
        sig[0] ^= 0xFF
        self.assertFalse(verify_signature(self.alice.public_key_hex, prefix,
                                          sig.hex()))

    def test_wrong_key_fails(self):
        prefix = frame_v2_prefix(1001, "alice", 1, [9707, 504])
        sig = self.alice.sign_frame(prefix)
        mallory = make_node(self.hub, self.registry, "mallory", self.td)
        self.assertFalse(verify_signature(mallory.public_key_hex, prefix, sig))

    def test_truncated_prefix_fails(self):
        prefix = frame_v2_prefix(1001, "alice", 1, [9707, 504])
        sig = self.alice.sign_frame(prefix)
        self.assertFalse(verify_signature(self.alice.public_key_hex,
                                          prefix[:-1], sig))

    def test_signed_frame_tamper_detected_end_to_end(self):
        """Flip one payload byte of a SIGNED frame in flight; verification fails.

        (The hub carries Frame objects in-process.) G1 closure at node level.
        """
        self.alice.send_raw([9707, 504], signed=True)
        frame = self.bob.recv(timeout=1.0)
        self.assertIsNotNone(frame)
        self.assertEqual(frame.version, VERSION_V2)
        self.assertTrue(verify_received(frame, self.hub))
        frame.tokens[0] ^= 0xFF  # tamper in flight (XOR: always differs)
        self.assertFalse(verify_received(frame, self.hub))


if __name__ == "__main__":
    unittest.main()
