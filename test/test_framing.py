"""Tests for proto.framing — binary token-ID frame codec."""
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from proto.framing import (FrameError, decode_frame, encode_frame,
                           read_varint, write_varint)
import io


class TestVarint(unittest.TestCase):
    def test_roundtrip(self):
        for value in (0, 1, 127, 128, 300, 16383, 16384, 151642, 2**32 - 1):
            buf = bytearray()
            write_varint(buf, value)
            self.assertEqual(read_varint(io.BytesIO(bytes(buf))), value)

    def test_negative_rejected(self):
        with self.assertRaises(FrameError):
            write_varint(bytearray(), -1)

    def test_truncated(self):
        with self.assertRaises(FrameError):
            read_varint(io.BytesIO(b"\x80"))  # continuation bit set, EOF

    def test_shift_cap_63_bits(self):
        # SPEC.md §3.2: the varint parser caps its shift at 63 bits — an
        # 11-byte varint (shift would exceed 63) is rejected; the largest
        # accepted encoding is 10 bytes (values up to 2**70 - 1).
        with self.assertRaises(FrameError):
            read_varint(io.BytesIO(b"\x80" * 10 + b"\x01"))
        buf = bytearray()
        write_varint(buf, 2**70 - 1)
        self.assertEqual(len(buf), 10)
        self.assertEqual(read_varint(io.BytesIO(bytes(buf))), 2**70 - 1)


class TestFrame(unittest.TestCase):
    def test_roundtrip(self):
        f = decode_frame(encode_frame(1001, "alice", 7, [9707, 504, 8315, 0, 151642]))
        self.assertEqual(f.channel, 1001)
        self.assertEqual(f.sender, "alice")
        self.assertEqual(f.seq, 7)
        self.assertEqual(f.tokens, [9707, 504, 8315, 0, 151642])

    def test_empty_tokens(self):
        f = decode_frame(encode_frame(1, "n", 0, []))
        self.assertEqual(f.tokens, [])

    def test_bad_magic(self):
        with self.assertRaises(FrameError):
            decode_frame(b"XX\x01\x00")

    def test_bad_version(self):
        data = bytearray(encode_frame(1, "n", 0, [1]))
        data[2] = 9
        with self.assertRaises(FrameError):
            decode_frame(bytes(data))

    def test_truncated_frame(self):
        with self.assertRaises(FrameError):
            decode_frame(encode_frame(1, "n", 0, [1, 2, 3])[:5])

    def test_sender_too_long(self):
        with self.assertRaises(FrameError):
            encode_frame(1, "x" * 256, 0, [])

    def test_size_matches(self):
        frame = encode_frame(1001, "alice", 1, [1, 2, 3])
        self.assertEqual(len(frame), decode_frame(frame).size())


if __name__ == "__main__":
    unittest.main()
