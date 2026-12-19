"""Tests for proto.framing v0.2 — signed-manifest frames (ROADMAP A5.1).

Spec pointers: spec/v0.3.md section 2 (layout, signature base, verification
order) and spec/SPEC.md Part II section 8. ROADMAP acceptance: byte-exact
roundtrip, wrong-version reject, wrong sig_len reject. Beyond the minimum
this file pins: the signature base IS the transmitted prefix (real Ed25519
key), truncation and trailing-byte rejection, encode-side signature-length
enforcement, v0.1 wire bytes unchanged (golden hex captured before the 0x02
dispatch landed), and varint edge cases through the v0.2 path.

Framing does NOT verify signatures (hub enforcement is ROADMAP A5.3) — the
DUMMY_SIG placeholder is legitimate input to this layer; TestSignatureBase
additionally exercises a real key end-to-end.
"""
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat

from proto.framing import (SIG_LEN, VERSION, VERSION_V2, Frame, FrameError,
                           decode_frame, encode_frame, encode_frame_v2)
from proto.node import verify_signature

DUMMY_SIG = bytes(range(64))  # 64-byte placeholder (framing is sig-agnostic)

# v0.1 golden wire bytes, captured from the pre-0x02 codec:
GOLDEN_V1_ALICE = "545401e90705616c6963650103eb4bf803fb40"
GOLDEN_V1_MIN = "54540101016e000101"


class TestFramingV2Roundtrip(unittest.TestCase):
    def test_byte_exact_roundtrip(self):
        """A5.1 acceptance: encode -> decode -> re-encode is byte-identical."""
        tokens = [9707, 504, 8315, 0, 151642]
        frame = encode_frame_v2(1001, "alice", 7, tokens, DUMMY_SIG)
        # Structural pins on the wire bytes.
        self.assertEqual(frame[:2], b"TT")
        self.assertEqual(frame[2], VERSION_V2)
        self.assertEqual(frame[-65], SIG_LEN)
        self.assertEqual(len(frame), len(encode_frame(1001, "alice", 7, tokens)) + 65)
        decoded = decode_frame(frame)
        self.assertEqual(decoded, Frame(channel=1001, sender="alice", seq=7,
                                        tokens=tokens, version=VERSION_V2,
                                        signature=DUMMY_SIG))
        again = encode_frame_v2(decoded.channel, decoded.sender, decoded.seq,
                                decoded.tokens, decoded.signature)
        self.assertEqual(again, frame)  # byte-exact
        self.assertEqual(decoded.size(), len(frame))

    def test_empty_tokens_roundtrip(self):
        frame = encode_frame_v2(1002, "bob", 0, [], DUMMY_SIG)
        decoded = decode_frame(frame)
        self.assertEqual(decoded.tokens, [])
        self.assertEqual(decoded.version, VERSION_V2)
        self.assertEqual(decoded.signature, DUMMY_SIG)

    def test_varint_edge_cases_roundtrip(self):
        seq = 2**40
        tokens = [2**35, 1, 2**63 - 1, 0, 127, 128]
        frame = encode_frame_v2(1005, "glm-node", seq, tokens, DUMMY_SIG)
        decoded = decode_frame(frame)
        self.assertEqual((decoded.channel, decoded.sender, decoded.seq,
                          decoded.tokens), (1005, "glm-node", seq, tokens))
        again = encode_frame_v2(decoded.channel, decoded.sender, decoded.seq,
                                decoded.tokens, decoded.signature)
        self.assertEqual(again, frame)

    def test_default_frame_is_v01(self):
        """Additive fields default to v0.1 semantics (old constructions still match)."""
        self.assertEqual(Frame(channel=1, sender="n", seq=0, tokens=[1]),
                         decode_frame(encode_frame(1, "n", 0, [1])))


class TestFramingV2Rejects(unittest.TestCase):
    def test_wrong_version_rejected(self):
        """A5.1 acceptance: any version byte other than 0x01/0x02 rejects."""
        for bad in (0, 3, 9, 0xFF):
            data = bytearray(encode_frame_v2(1, "n", 0, [1], DUMMY_SIG))
            data[2] = bad
            with self.assertRaises(FrameError) as cm:
                decode_frame(bytes(data))
            self.assertIn("unsupported version", str(cm.exception))

    def test_wrong_sig_len_rejected(self):
        """A5.1 acceptance: sig_len must be exactly 0x40."""
        good = encode_frame_v2(1001, "alice", 1, [5], DUMMY_SIG)
        prefix, sig = good[:-65], good[-64:]
        for bad in (0x00, 0x20, 0x3F, 0x41, 0x80, 0xFF):
            with self.assertRaises(FrameError) as cm:
                decode_frame(prefix + bytes([bad]) + sig)
            self.assertIn("sig_len", str(cm.exception))

    def test_truncated_v2_rejected(self):
        """Any cut before the full 65-byte signature tail rejects."""
        good = encode_frame_v2(1001, "alice", 7, [1, 2, 3], DUMMY_SIG)
        for cut in range(len(good) - 70, len(good)):
            with self.assertRaises(FrameError):
                decode_frame(good[:cut])
        self.assertEqual(len(decode_frame(good).signature), SIG_LEN)

    def test_trailing_bytes_rejected_v2_only(self):
        good = encode_frame_v2(1001, "alice", 1, [5], DUMMY_SIG)
        with self.assertRaises(FrameError) as cm:
            decode_frame(good + b"\x00")
        self.assertIn("trailing", str(cm.exception))
        # v0.1 decode stays trailing-tolerant: the 0x02 addition is additive.
        legacy = encode_frame(1001, "alice", 1, [5])
        self.assertEqual(decode_frame(legacy + b"\xff").tokens, [5])

    def test_encode_v2_enforces_signature_length(self):
        for bad in (b"", b"\x00" * 63, b"\x00" * 65, DUMMY_SIG + b"\x00"):
            with self.assertRaises(FrameError) as cm:
                encode_frame_v2(1, "n", 0, [1], bad)
            self.assertIn("signature", str(cm.exception))
        # bytes-like input of exactly 64 bytes is accepted.
        f = encode_frame_v2(1, "n", 0, [1], bytearray(DUMMY_SIG))
        self.assertEqual(decode_frame(f).signature, DUMMY_SIG)

    def test_v2_sender_too_long(self):
        with self.assertRaises(FrameError):
            encode_frame_v2(1, "x" * 256, 0, [], DUMMY_SIG)


class TestSignatureBase(unittest.TestCase):
    def test_signature_base_is_transmitted_prefix(self):
        """Spec v0.3 section 2.2: the signed bytes ARE the wire prefix."""
        key = Ed25519PrivateKey.generate()
        ch, sender, seq = 1002, "bob", 42
        tokens = [151643, 1, 2]
        frame = encode_frame_v2(ch, sender, seq, tokens, DUMMY_SIG)
        prefix = frame[:-65]  # everything before sig_len
        sig = key.sign(prefix)
        real = encode_frame_v2(ch, sender, seq, tokens, sig)
        self.assertEqual(real[:-65], prefix)  # prefix independent of signature
        pub_hex = key.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw).hex()
        self.assertTrue(verify_signature(pub_hex, prefix, sig.hex()))
        tampered = bytearray(prefix)
        tampered[-1] ^= 0xFF  # XOR: guaranteed to differ (no 1/256 no-op)
        self.assertFalse(verify_signature(pub_hex, bytes(tampered), sig.hex()))
        decoded = decode_frame(real)
        self.assertEqual(decoded.version, VERSION_V2)
        self.assertEqual(decoded.signature, sig)


class TestV01Unchanged(unittest.TestCase):
    def test_v01_wire_bytes_unchanged(self):
        """Golden pins: the additive 0x02 work must not move v0.1 bytes."""
        self.assertEqual(
            encode_frame(1001, "alice", 1, [9707, 504, 8315]).hex(),
            GOLDEN_V1_ALICE)
        self.assertEqual(encode_frame(1, "n", 0, [1]).hex(), GOLDEN_V1_MIN)
        f = decode_frame(bytes.fromhex(GOLDEN_V1_ALICE))
        self.assertEqual((f.channel, f.sender, f.seq), (1001, "alice", 1))
        self.assertEqual(f.tokens, [9707, 504, 8315])
        self.assertEqual(f.version, VERSION)
        self.assertEqual(f.signature, b"")
        self.assertEqual(f.size(), len(bytes.fromhex(GOLDEN_V1_ALICE)))


if __name__ == "__main__":
    unittest.main()
