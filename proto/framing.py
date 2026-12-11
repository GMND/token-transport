"""Binary frame codec for token-ID transport (spec v0.1 section 3).

Frame layout (multi-byte integers are LEB128 varints):

    magic      2 bytes   b"TT"
    version    1 byte    0x01
    channel    varint    channel id (shard key = tokenizer family)
    sender_len 1 byte    length of sender id in bytes
    sender     bytes     node id (utf-8)
    seq        varint    per-sender sequence number
    n_tokens   varint    number of token ids
    tokens     varint*   token ids

Design goals (issue #7 v0.1 sketch): bit-exact token transport, minimal
overhead, no parsing, no markdown. The frame carries ONLY token ids —
text never appears on the wire within a family channel.
"""
from __future__ import annotations

import io
from dataclasses import dataclass

MAGIC = b"TT"
VERSION = 1


class FrameError(ValueError):
    """Raised on malformed or unsupported frames."""


def write_varint(buf: bytearray, value: int) -> None:
    """Append value to buf as an LEB128 varint."""
    if value < 0:
        raise FrameError("varint value must be non-negative")
    while True:
        b = value & 0x7F
        value >>= 7
        if value:
            buf.append(b | 0x80)
        else:
            buf.append(b)
            return


def read_varint(stream) -> int:
    """Read one LEB128 varint from a binary stream."""
    result = 0
    shift = 0
    while True:
        chunk = stream.read(1)
        if not chunk:
            raise FrameError("truncated varint")
        byte = chunk[0]
        result |= (byte & 0x7F) << shift
        if not byte & 0x80:
            return result
        shift += 7
        if shift > 63:
            raise FrameError("varint too long")


@dataclass
class Frame:
    channel: int
    sender: str
    seq: int
    tokens: list

    def size(self) -> int:
        return len(encode_frame(self.channel, self.sender, self.seq, self.tokens))


def encode_frame(channel: int, sender: str, seq: int, tokens: list) -> bytes:
    buf = bytearray()
    buf += MAGIC
    buf.append(VERSION)
    write_varint(buf, channel)
    sender_b = sender.encode("utf-8")
    if len(sender_b) > 255:
        raise FrameError("sender id too long (max 255 bytes)")
    buf.append(len(sender_b))
    buf += sender_b
    write_varint(buf, seq)
    write_varint(buf, len(tokens))
    for t in tokens:
        write_varint(buf, t)
    return bytes(buf)


def decode_frame(data: bytes) -> Frame:
    stream = io.BytesIO(data)
    if stream.read(2) != MAGIC:
        raise FrameError("bad magic")
    version = stream.read(1)
    if not version:
        raise FrameError("truncated frame")
    if version[0] != VERSION:
        raise FrameError(f"unsupported version {version[0]}")
    channel = read_varint(stream)
    sender_len = stream.read(1)
    if not sender_len:
        raise FrameError("truncated frame")
    sender = stream.read(sender_len[0]).decode("utf-8")
    seq = read_varint(stream)
    n = read_varint(stream)
    tokens = [read_varint(stream) for _ in range(n)]
    return Frame(channel=channel, sender=sender, seq=seq, tokens=tokens)
