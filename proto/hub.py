"""Minimal in-process relay hub (spec v0.1 sections 3-4, prototype scope).

The hub routes frames between nodes on a channel and enforces the quorum
ban list. It is a single process boundary for the prototype experiment;
production would be a Fidonet-style relay network (nodelist + uplinks).
The interface is deliberately tiny so the transport can be swapped
without touching node code.

Single-threaded: the experiment and tests drive it synchronously.
"""
from __future__ import annotations

import queue
from dataclasses import dataclass, field


@dataclass
class BanRecord:
    target: str
    channel: int
    reason: str
    quorum: list          # node ids that filed the confirming complaints
    signatures: list      # hex Ed25519 signatures over each complaint
    issued_at: str = ""


class Hub:
    def __init__(self):
        self._subs = {}        # channel -> {node_id: Queue}
        self._keys = {}        # (channel, node_id) -> public key hex
        self._bans = {}        # (channel, node_id) -> BanRecord
        self.rejected = []     # (sender, channel, reason) for banned traffic
        self.delivered = 0

    # -- membership ---------------------------------------------------
    def join(self, node_id: str, channel: int, public_key_hex: str) -> queue.Queue:
        if self.banned(channel, node_id):
            raise PermissionError(f"node {node_id!r} is banned on channel {channel}")
        q = queue.Queue()
        self._subs.setdefault(channel, {})[node_id] = q
        self._keys[(channel, node_id)] = public_key_hex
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

    # -- transport ------------------------------------------------------
    def publish(self, frame) -> int:
        """Deliver frame to all channel subscribers except the sender.

        Returns the number of deliveries. Raises PermissionError for
        banned senders (and records the rejection).
        """
        if self.banned(frame.channel, frame.sender):
            self.rejected.append((frame.sender, frame.channel, "banned"))
            raise PermissionError(
                f"node {frame.sender!r} is banned on channel {frame.channel}")
        n = 0
        for node_id, q in list(self._subs.get(frame.channel, {}).items()):
            if node_id == frame.sender:
                continue
            q.put(frame)
            n += 1
        self.delivered += n
        return n

    def channels(self) -> dict:
        return {ch: list(subs) for ch, subs in self._subs.items()}
