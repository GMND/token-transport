"""Binary frame codec for token-ID transport (spec v0.1 section 3, v0.3 section 2).

Frame layout (multi-byte integers are LEB128 varints):

    v0.1 (version byte 0x01):
    magic      2 bytes   b"TT"
    version    1 byte    0x01
    channel    varint    channel id (shard key = tokenizer family)
    sender_len 1 byte    length of sender id in bytes
    sender     bytes     node id (utf-8)
    seq        varint    per-sender sequence number
    n_tokens   varint    number of token ids
    tokens     varint*   token ids

    v0.2 (version byte 0x02, spec v0.3 section 2.1) appends a trailing
    signature block to the same body:
    sig_len    1 byte    must be 0x40 (64)
    signature  64 bytes  Ed25519 signature over the prefix (magic ... tokens)

    The signature base is the transmitted prefix itself — everything before
    sig_len — with no canonicalization (spec v0.3 section 2.2). The trailing
    placement keeps the frame self-delimiting: a v0.1-only decoder fails
    safely at the version byte before misparsing anything, and a v0.2 decode
    rejects trailing bytes so the signature base stays unambiguous.

Design goals (issue #7 v0.1 sketch): bit-exact token transport, minimal
overhead, no parsing, no markdown. The frame carries ONLY token ids —
text never appears on the wire within a family channel.

The 0x02 addition is strictly additive (ROADMAP A5.1): encode_frame emits
byte-identical v0.1 output as before, and decode_frame dispatches on the
version byte (0x01 legacy path, 0x02 signed-manifest path, anything else
FrameError). Signature VERIFICATION is not done here — that is the hub/node
job (signing: ROADMAP A5.2; hub-side enforcement ships in ``proto/hub.py``,
ROADMAP A5.3); this layer guarantees the layout, the sig_len pin,
and that a decoded v0.2 Frame carries (channel, sender, seq, tokens,
signature) for the verifier. Re-encoding a v0.2 Frame preserves both
version and signature (spool integration: ``proto/spool.py``, A5.3).
"""
from __future__ import annotations

import io
from dataclasses import dataclass

MAGIC = b"TT"
VERSION = 1
VERSION_V2 = 2
SIG_LEN = 0x40  # Ed25519 signatures are 64 bytes (spec v0.3 section 2.1)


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


def _encode_prefix(version: int, channel: int, sender: str, seq: int,
                   tokens: list) -> bytes:
    """Magic + version + channel + sender + seq + tokens.

    Shared by both wire versions: the v0.2 signature base IS these bytes
    (spec v0.3 section 2.2), so one builder keeps v0.1 bit-exact and makes
    "prefix == transmitted bytes" true by construction.
    """
    buf = bytearray()
    buf += MAGIC
    buf.append(version)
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


@dataclass
class Frame:
    """One decoded wire frame: the routing fields plus the token payload.

    ``version`` records the wire version (0x01 legacy / 0x02 signed
    manifest) and ``signature`` carries the v0.2 Ed25519 signature over
    the transmitted prefix; re-encoding preserves both (spool restart
    safety, ROADMAP A5.3).
    """

    channel: int
    sender: str
    seq: int
    tokens: list
    version: int = VERSION    # wire version (0x01 legacy, 0x02 signed manifest)
    signature: bytes = b""    # v0.2 only: Ed25519 signature over the prefix

    def size(self) -> int:
        """Return the encoded wire size (bytes) of this frame."""
        if self.version == VERSION_V2:
            return len(encode_frame_v2(self.channel, self.sender, self.seq,
                                       self.tokens, self.signature))
        return len(encode_frame(self.channel, self.sender, self.seq, self.tokens))


def encode_frame(channel: int, sender: str, seq: int, tokens: list) -> bytes:
    """Encode a v0.1 frame (byte-identical to the pre-0x02 codec)."""
    return _encode_prefix(VERSION, channel, sender, seq, tokens)


def frame_v2_prefix(channel: int, sender: str, seq: int,
                    tokens: list) -> bytes:
    """Return the v0.2 signature base (spec v0.3 section 2.2).

    The exact prefix that is transmitted before the trailing ``sig_len`` +
    signature block. Sign THESE bytes (``Node.sign_frame``, ROADMAP A5.2);
    the full frame is ``prefix + bytes([SIG_LEN]) + signature``.
    ``encode_frame_v2`` frames the same prefix, so "what you sign" is
    byte-identical to "what goes on the wire" by construction (pinned in
    test/test_node_signing.py).
    """
    return _encode_prefix(VERSION_V2, channel, sender, seq, tokens)


def encode_frame_v2(channel: int, sender: str, seq: int, tokens: list,
                    signature: bytes) -> bytes:
    """Encode a v0.2 signed-manifest frame (spec v0.3 section 2.1).

    Layout: the v0.1 body with version byte 0x02, then sig_len (0x40) and
    the 64-byte Ed25519 signature. The signature base is ``frame_v2_prefix
    (...)`` — the transmitted prefix itself; node-side signing is wired in
    ROADMAP A5.2 (``Node.sign_frame``). This function frames, it does not
    sign.
    """
    sig = bytes(signature)
    if len(sig) != SIG_LEN:
        raise FrameError(
            f"signature must be exactly {SIG_LEN} bytes, got {len(sig)}")
    return frame_v2_prefix(channel, sender, seq, tokens) + bytes([SIG_LEN]) + sig


def decode_frame(data: bytes) -> Frame:
    """Decode a wire frame, dispatching on the version byte.

    0x01 -> legacy path (semantics unchanged); 0x02 -> signed-manifest path
    (sig_len must be 0x40, exactly 64 signature bytes, nothing trailing);
    any other version -> FrameError("unsupported version N").
    """
    stream = io.BytesIO(data)
    if stream.read(2) != MAGIC:
        raise FrameError("bad magic")
    version = stream.read(1)
    if not version:
        raise FrameError("truncated frame")
    if version[0] == VERSION:
        return _decode_v1(stream)
    if version[0] == VERSION_V2:
        return _decode_v2(stream)
    raise FrameError(f"unsupported version {version[0]}")


def _read_sender(stream, length: int) -> str:
    """Read the sender field and UTF-8-decode it, mapping bad bytes to FrameError.

    S2 fuzz hardening (ROADMAP Phase S): a mutated wire frame can carry
    arbitrary bytes in the sender field, and ``str.decode`` would raise
    UnicodeDecodeError — escaping ``decode_frame`` as a non-FrameError and
    breaking the wire contract "malformed input raises exactly FrameError"
    (pinned by test/test_fuzz_framing.py). Sender is a UTF-8 node id per
    spec v0.1 section 3; anything else is malformed framing.
    """
    raw = stream.read(length)
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise FrameError("sender id is not valid UTF-8") from exc


def _decode_v1(stream) -> Frame:
    """Legacy body parse; trailing bytes stay tolerated.

    Invalid-UTF-8 senders raise FrameError (S2 hardening, ROADMAP Phase S).
    """
    channel = read_varint(stream)
    sender_len = stream.read(1)
    if not sender_len:
        raise FrameError("truncated frame")
    sender = _read_sender(stream, sender_len[0])
    seq = read_varint(stream)
    n = read_varint(stream)
    tokens = [read_varint(stream) for _ in range(n)]
    return Frame(channel=channel, sender=sender, seq=seq, tokens=tokens)


def _decode_v2(stream) -> Frame:
    """Signed-manifest body parse (spec v0.3 section 2.2)."""
    channel = read_varint(stream)
    sender_len = stream.read(1)
    if not sender_len:
        raise FrameError("truncated frame")
    sender = _read_sender(stream, sender_len[0])
    seq = read_varint(stream)
    n = read_varint(stream)
    tokens = [read_varint(stream) for _ in range(n)]
    sig_len = stream.read(1)
    if not sig_len:
        raise FrameError("truncated frame")
    if sig_len[0] != SIG_LEN:
        raise FrameError(f"bad sig_len {sig_len[0]}: expected {SIG_LEN} (0x40)")
    signature = stream.read(SIG_LEN)
    if len(signature) != SIG_LEN:
        raise FrameError("truncated frame")
    if stream.read(1):
        # 0x02 frames are self-delimiting: bytes after the signature would
        # make the signature base ambiguous — reject instead of ignoring.
        raise FrameError("trailing bytes after signature")
    return Frame(channel=channel, sender=sender, seq=seq, tokens=tokens,
                 version=VERSION_V2, signature=signature)
