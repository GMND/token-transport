"""File-backed store-and-forward spool (ROADMAP item A1, BBS lineage).

The prototype hub is in-process: its subscriber queues die with the hub
instance. The spool adds the simplest zero-cost resilience primitive from
the BBS/FidoNet lineage — store-and-forward:

  * every published frame is appended to a per-channel append-only log
    (``channel_<ch>.log`` — one file per channel, one canonical wire-hex
    record per line);
  * each node's consumption state is a cursor (``channel_<ch>.cursors.json``
    maps node_id -> highest log index the node has already received);
  * when a node joins (or rejoins after a hub restart), the hub drains all
    log entries after that node's cursor — FIFO, excluding the node's own
    frames — into its inbox queue, then advances the cursor.

Delivery semantics (deliberately minimal):

  * offline / not-yet-joined receivers: frames published while they are
    not subscribed are spooled and delivered on their next join,
    bit-exact and in order (at-least-once per channel membership);
  * online receivers: delivered live exactly as before, and their cursor
    is advanced past the entry, so a later rejoin never duplicates them;
  * banned senders: the hub rejects them before the spool is touched.

Durability is OS-level (append + flush, no fsync): the spool survives hub
instance destruction and process restarts on the same machine, which is
the A1 acceptance bar. A fsync-per-append knob can come with Phase S
benchmarks if it earns its cost.

Configuration: the spool directory is a hub configuration knob
(``Hub(spool_dir=...)``). Item A2 validated the *node* config with a closed
schema (node_id/family/tokenizer only), so hub-level knobs like this are
not part of the node config file. The sane default is ``None`` = spooling
disabled, so the experiment and all existing in-memory behaviour stay
side-effect free unless opted in.
"""
from __future__ import annotations

import json
import os
from pathlib import Path

from .framing import (Frame, VERSION_V2, decode_frame, encode_frame,
                      encode_frame_v2)
from .ttlog import log_event


class SpoolError(RuntimeError):
    """Raised on corrupt or unreadable spool state."""


class Spool:
    """Per-channel append-only message log with per-node delivery cursors."""

    def __init__(self, directory, telemetry_tag=None):
        """Create a spool rooted at ``directory`` (created if missing).

        ``telemetry_tag`` (optional, alpha.9 Stage-3 dogfood tooling) adds
        one field (e.g. ``relay=True``) to the ``spool.append``/``spool.drain``
        telemetry records this spool emits, so a log aggregator can tell a
        consumer's OWN spool apart from hub spools when several spools log
        into one evidence set. It never changes behavior: the wire bytes,
        the cursor semantics, and every return value are untouched.
        """
        self.dir = Path(directory)
        self.dir.mkdir(parents=True, exist_ok=True)
        self.telemetry_tag = dict(telemetry_tag or {})

    # -- paths ----------------------------------------------------------
    def _log_path(self, channel: int) -> Path:
        return self.dir / f"channel_{channel}.log"

    def _cursor_path(self, channel: int) -> Path:
        return self.dir / f"channel_{channel}.cursors.json"

    # -- write path -------------------------------------------------------
    def append(self, channel: int, frame: Frame) -> int:
        """Append the frame's canonical wire bytes; return the entry index.

        The record is the exact wire encoding (hex, one per line), so a
        drained frame is bit-exact with what was published. Version-aware
        (ROADMAP A5.3): a 0x02 signed manifest is re-encoded with its
        version byte AND trailing signature intact, so a drained frame
        still verifies against the registered key; a 0x01 frame keeps the
        legacy encoding. (Before A5.3 the spool always re-encoded via
        ``encode_frame``, silently dropping version+signature — the
        framing.py contract "re-encoding a v0.2 Frame must preserve both"
        is now honoured here.)
        """
        if frame.version == VERSION_V2:
            wire = encode_frame_v2(frame.channel, frame.sender, frame.seq,
                                   frame.tokens, frame.signature).hex()
        else:
            wire = encode_frame(frame.channel, frame.sender, frame.seq,
                                frame.tokens).hex()
        with open(self._log_path(channel), "a", encoding="ascii") as fh:
            fh.write(wire + "\n")
            fh.flush()
        index = self.count(channel) - 1
        log_event("spool.append", channel=channel, index=index,
                  sender=frame.sender, seq=frame.seq, bytes=len(wire),
                  **self.telemetry_tag)
        return index

    def mark_delivered(self, channel: int, node_id: str, index: int) -> None:
        """Advance node_id's cursor to index (never backwards)."""
        cursors = self._load_cursors(channel)
        if cursors.get(node_id, -1) < index:
            cursors[node_id] = index
            self._save_cursors(channel, cursors)

    # -- read path ---------------------------------------------------------
    def count(self, channel: int) -> int:
        """Return the channel log entry count (0 when no log exists yet)."""
        return len(self._read_log(channel))

    def pending_for(self, channel: int, node_id: str) -> list:
        """Return node_id's pending frames: everything after its cursor, FIFO.

        The node's own frames are excluded; the cursor advances past them.
        """
        entries = self._read_log(channel)
        cursor = self._load_cursors(channel).get(node_id, -1)
        out = []
        for i in range(cursor + 1, len(entries)):
            frame = decode_frame(bytes.fromhex(entries[i]))
            if frame.sender != node_id:
                out.append(frame)
        if len(entries) > cursor + 1:
            self.mark_delivered(channel, node_id, len(entries) - 1)
        if out:
            log_event("spool.drain", channel=channel, node_id=node_id,
                      frames=len(out), **self.telemetry_tag)
        return out

    def pending_indices(self, channel: int, node_id: str) -> list:
        """Return (index, frame) pairs after the cursor, FIFO — NO advance.

        The read-only companion of ``pending_for`` for consumers that must
        mark delivery PER ENTRY (the alpha.8 relay's peer link, ``proto/
        relay.py``): a failed forward leaves its entry pending for the next
        drain, so a crash mid-drain loses nothing. The consumer's own frames
        are excluded, same as ``pending_for``. The cursor is NOT advanced —
        call ``mark_delivered`` per successful forward.
        """
        entries = self._read_log(channel)
        cursor = self._load_cursors(channel).get(node_id, -1)
        out = []
        for i in range(cursor + 1, len(entries)):
            frame = decode_frame(bytes.fromhex(entries[i]))
            if frame.sender != node_id:
                out.append((i, frame))
        return out

    def cursor(self, channel: int, node_id: str) -> int:
        """Highest log index node_id has consumed (-1 = never)."""
        return self._load_cursors(channel).get(node_id, -1)

    # -- internals ------------------------------------------------------------
    def _read_log(self, channel: int) -> list:
        path = self._log_path(channel)
        if not path.exists():
            return []
        with open(path, "r", encoding="ascii") as fh:
            return [ln.strip() for ln in fh if ln.strip()]

    def _load_cursors(self, channel: int) -> dict:
        path = self._cursor_path(channel)
        if not path.exists():
            return {}
        try:
            with open(path, "r", encoding="utf-8") as fh:
                data = json.load(fh)
        except (json.JSONDecodeError, OSError) as exc:
            raise SpoolError(f"corrupt cursor file {path}: {exc}") from exc
        if not isinstance(data, dict):
            raise SpoolError(f"corrupt cursor file {path}: not a JSON object")
        return data

    def _save_cursors(self, channel: int, cursors: dict) -> None:
        path = self._cursor_path(channel)
        tmp = path.with_suffix(".tmp")
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(cursors, fh, sort_keys=True)
            fh.flush()
        os.replace(tmp, path)  # atomic on Windows and POSIX
