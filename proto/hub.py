"""Minimal in-process relay hub (spec v0.1 sections 3-4, prototype scope).

The hub routes frames between nodes on a channel and enforces the quorum
ban list. It is a single process boundary for the prototype experiment;
production would be a Fidonet-style relay network (nodelist + uplinks).
The interface is deliberately tiny so the transport can be swapped
without touching node code.

Single-threaded: the experiment and tests drive it synchronously.

Store-and-forward (ROADMAP item A1): pass ``spool_dir`` to make the hub
file-backed — every published frame is appended to a per-channel log and
drained FIFO into a receiver's inbox when it (re)joins, so messages for
offline or not-yet-joined receivers survive hub restarts. The default
``None`` keeps the hub purely in-memory (prototype/experiment behavior
unchanged).
"""
from __future__ import annotations

import queue
from dataclasses import dataclass, field

from .spool import Spool
from .ttlog import log_event


@dataclass
class BanRecord:
    target: str
    channel: int
    reason: str
    quorum: list          # node ids that filed the confirming complaints
    signatures: list      # hex Ed25519 signatures over each complaint
    issued_at: str = ""


class Hub:
    def __init__(self, spool_dir=None):
        self._subs = {}        # channel -> {node_id: Queue}
        self._keys = {}        # (channel, node_id) -> public key hex
        self._bans = {}        # (channel, node_id) -> BanRecord
        self.rejected = []     # (sender, channel, reason) for banned traffic
        self.delivered = 0
        # File-backed store-and-forward spool (ROADMAP A1); None = disabled.
        self.spool = Spool(spool_dir) if spool_dir is not None else None

    # -- membership ---------------------------------------------------
    def join(self, node_id: str, channel: int, public_key_hex: str) -> queue.Queue:
        if self.banned(channel, node_id):
            raise PermissionError(f"node {node_id!r} is banned on channel {channel}")
        q = queue.Queue()
        self._subs.setdefault(channel, {})[node_id] = q
        self._keys[(channel, node_id)] = public_key_hex
        if self.spool is not None:
            # Store-and-forward drain (ROADMAP A1): everything spooled for
            # this node since its cursor lands in its inbox, FIFO, now.
            for frame in self.spool.pending_for(channel, node_id):
                q.put(frame)
        return q

    def public_key(self, channel: int, node_id: str):
        return self._keys.get((channel, node_id))

    # -- bans ----------------------------------------------------------
    def banned(self, channel: int, node_id: str) -> bool:
        return (channel, node_id) in self._bans

    def ban_record(self, channel: int, node_id: str):
        return self._bans.get((channel, node_id))

    def apply_ban(self, record: BanRecord) -> None:
        """Apply a quorum-signed ban record (signatures pre-verified by caller)."""
        self._bans[(record.channel, record.target)] = record
        self._subs.get(record.channel, {}).pop(record.target, None)
        log_event("hub.ban_applied", target=record.target, channel=record.channel,
                  quorum=list(record.quorum), reason=record.reason,
                  issued_at=record.issued_at)

    # -- transport ------------------------------------------------------
    def publish(self, frame) -> int:
        """Deliver frame to all channel subscribers except the sender.

        Returns the number of deliveries. Raises PermissionError for
        banned senders (and records the rejection). When a spool is
        configured, the frame is appended to the channel log first and
        live recipients' cursors are advanced past it (no duplicates on
        rejoin); banned senders are rejected before anything is spooled.
        """
        if self.banned(frame.channel, frame.sender):
            self.rejected.append((frame.sender, frame.channel, "banned"))
            log_event("hub.publish_rejected", level="WARNING", sender=frame.sender,
                      channel=frame.channel, seq=frame.seq, reason="banned")
            raise PermissionError(
                f"node {frame.sender!r} is banned on channel {frame.channel}")
        index = None
        if self.spool is not None:
            index = self.spool.append(frame.channel, frame)
        n = 0
        for node_id, q in list(self._subs.get(frame.channel, {}).items()):
            if node_id == frame.sender:
                continue
            q.put(frame)
            n += 1
        if index is not None:
            # Live recipients already got the frame: advance their cursors
            # past this entry so a rejoin never duplicates it. The sender's
            # cursor advances too (drain skips its own frames anyway).
            for node_id in list(self._subs.get(frame.channel, {})):
                self.spool.mark_delivered(frame.channel, node_id, index)
        self.delivered += n
        log_event("hub.publish", sender=frame.sender, channel=frame.channel,
                  seq=frame.seq, deliveries=n, spool_index=index)
        return n

    def channels(self) -> dict:
        return {ch: list(subs) for ch, subs in self._subs.items()}
