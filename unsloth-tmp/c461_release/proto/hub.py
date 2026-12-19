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

Strict-channel enforcement (ROADMAP item A5.3, spec v0.3 §8.2/§9):
``set_channel_mode(ch, "strict" | "legacy")`` — the spec's §9.1 name
``"auth"`` normalizes to ``"strict"``, as on the node side. Channels
default to ``"legacy"``: exact 0x01 behavior, ban list only (§10 compat
window). On a strict channel every published frame must be a 0x02 signed
manifest passing the full §8.2 check set, in order:

  1. version — 0x01 (unsigned) frames are rejected;
  2. key — the sender must be registered via ``join(public_key_hex)``;
  3. signature — Ed25519 over the exact transmitted prefix
     (``frame_v2_prefix`` rebuilt from the frame's fields; byte-identity
     with the wire prefix is pinned in test/test_node_signing.py);
  4. seq — monotonic per (channel, sender): ``seq > last_seq`` or the
     frame is rejected as replay/reorder (§9.3; gaps are tolerated, and
     only accepted frames advance ``last_seq``).

Rejected frames are recorded (``rejected`` list, ``hub.publish_rejected``
log event) and raise ``StrictChannelError`` BEFORE anything is spooled or
delivered — same ordering contract as ban rejections. Re-registration
(``join``) replaces the key and resets the seq state for that
(channel, node_id): a new key is a new session (§9.2). Legacy channels
route every version unverified (mixed-fleet degradation, §9.1/§10).

Join-time attestation record (spec v0.3 §9.4, issue #39): ``join`` takes
an optional ``vocab_sha256`` and records ``(channel, node_id) →
(public_key_hex, vocab_sha256)`` — the auditable attestation root that
makes the frame-trust chain explicit: pinned file (sha256) → registry
entry (vocab_sha256, channel) → join-time key registration → per-frame
signature. Query it with ``attestation(channel, node_id)``; a 3-arg join
records ``None``; re-registration replaces the record (§9.2).

Active-node census (owner instruction 7784316117 §2, items 7-15):
``join`` takes two OPTIONAL census fields (``node_version``,
``build_id``); ``census(channel=None)`` returns the live nodes per
channel with the version and build each one reported; ``status`` and
the forum ``snapshot()`` expose it; ttlog records ``hub.node_join``,
``hub.node_leave`` and ``hub.census``. An old node sends neither
field and is recorded as ``"unknown"`` — old nodes stay joinable
(item 12). The frame wire bytes are UNCHANGED (item 24) and
``PROTOCOL`` stays 1: this is a compatible field addition only.
"""
from __future__ import annotations

import queue
from dataclasses import dataclass

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import (
    Ed25519PublicKey,
)

from .framing import VERSION_V2, frame_v2_prefix
from .spool import Spool
from .ttlog import log_event


#: Census value for a node that reported no version/build (item 12).
UNKNOWN = "unknown"


@dataclass
class BanRecord:
    """One quorum ban record: target, channel, reason, and the proof.

    ``quorum`` lists the node ids that filed the confirming complaints;
    ``signatures`` holds the hex Ed25519 signature over each complaint
    (spec v0.1 §5 — a ban is only as strong as its quorum proof).
    """

    target: str
    channel: int
    reason: str
    quorum: list          # node ids that filed the confirming complaints
    signatures: list      # hex Ed25519 signatures over each complaint
    issued_at: str = ""


class StrictChannelError(PermissionError):
    """A frame was rejected by strict-channel enforcement (ROADMAP A5.3).

    Subclasses ``PermissionError`` so callers that only know the ban-
    rejection contract keep working unchanged. ``reason`` carries the short
    code (``unsigned`` / ``unregistered`` / ``bad_signature`` / ``replay``)
    that also lands in ``Hub.rejected`` and the ``hub.publish_rejected``
    log event.
    """

    def __init__(self, reason: str, message: str):
        """Bind the short rejection reason code to the message."""
        super().__init__(message)
        self.reason = reason


def _verify_frame_signature(public_key_hex: str, frame) -> bool:
    """Ed25519-verify a v0.2 frame against a registered key (spec §8.2 step 3).

    The signature base is the exact transmitted prefix — rebuilt here from
    the decoded fields (canonical varints make the rebuild byte-identical
    to the wire prefix; pinned in test/test_node_signing.py and
    test/test_v03_security.py). Same semantics as the node-side public
    ``proto.node.verify_signature``; the hub keeps its own copy so the
    relay never imports the node/tokenizer stack (layering: a future
    networked hub — G3 — must not carry node dependencies).
    """
    prefix = frame_v2_prefix(frame.channel, frame.sender, frame.seq,
                             frame.tokens)
    try:
        Ed25519PublicKey.from_public_bytes(
            bytes.fromhex(public_key_hex)).verify(frame.signature, prefix)
        return True
    except (InvalidSignature, ValueError):
        return False


class Hub:
    """In-process relay hub: routes frames per channel and enforces policy.

    Routing (spec/SPEC.md Part I sections 4-5): ``publish`` delivers a frame to every
    subscriber on its channel except the sender; ``join`` registers a
    node and returns its inbox. Policy: the quorum ban list plus optional
    strict-channel enforcement (ROADMAP A5.3; spec v0.3 §8.2/§9 — see the
    module docstring for the full check set). ``spool_dir`` switches on
    file-backed store-and-forward (ROADMAP A1).
    """

    def __init__(self, spool_dir=None):
        """Create a hub; pass ``spool_dir`` to enable the file-backed spool (A1)."""
        self._subs = {}        # channel -> {node_id: Queue}
        self._keys = {}        # (channel, node_id) -> public key hex
        # §9.4 attestation record (issue #39): (channel, node_id) ->
        # (public_key_hex, vocab_sha256|None); None vocab = 3-arg join.
        self._attest = {}
        self._bans = {}        # (channel, node_id) -> BanRecord
        self._channel_modes = {}  # channel -> "strict"|"legacy" (A5.3; default legacy)
        self._last_seq = {}       # (channel, node_id) -> highest accepted seq (§9.3)
        # Active-node census (owner instruction 7784316117 §2): the live
        # subscription record per (channel, node_id) — the queue identity
        # plus the version/build the node reported at join time. One entry
        # per live node; leave() drops it (a stale cleanup never drops the
        # current entry — the same identity guard as the subscription).
        self._census = {}
        self.rejected = []     # (sender, channel, reason) for banned traffic
        self.delivered = 0
        # File-backed store-and-forward spool (ROADMAP A1); None = disabled.
        self.spool = Spool(spool_dir) if spool_dir is not None else None

    # -- membership ---------------------------------------------------
    def join(self, node_id: str, channel: int, public_key_hex: str,
             vocab_sha256: str | None = None,
             node_version: str | None = None,
             build_id: str | None = None) -> queue.Queue:
        """Register node_id on channel and return its delivery inbox.

        Banned nodes are rejected (PermissionError). The public key is
        registered/replaced and the strict-mode seq state reset for this
        (channel, node_id) — §9.2: a new key is a new session. The
        optional ``vocab_sha256`` extends the registration to the §9.4
        attestation record ``(channel, node_id) → (public_key_hex,
        vocab_sha256)`` (``None`` for 3-arg joins; a re-registration
        replaces the record). With a spool configured, everything spooled
        for this node since its cursor drains FIFO into the inbox now
        (ROADMAP A1).

        Census fields (owner instruction 7784316117 §2): ``node_version``
        and ``build_id`` are OPTIONAL and recorded in the active-node
        census for this (channel, node_id). A node that omits them is
        recorded as ``"unknown"`` — an old node stays joinable (item 12).
        The registration, the strict-mode gate, and the wire bytes are
        unaffected by both fields.
        """
        if self.banned(channel, node_id):
            raise PermissionError(f"node {node_id!r} is banned on channel {channel}")
        q = queue.Queue()
        self._subs.setdefault(channel, {})[node_id] = q
        self._keys[(channel, node_id)] = public_key_hex
        # §9.4 attestation record (issue #39): the audit root linking the
        # registry pin to the per-frame signature. One current record per
        # (channel, node_id) — re-registration (§9.2) replaces it.
        self._attest[(channel, node_id)] = (public_key_hex, vocab_sha256)
        # Census record (instruction items 8-12): one live entry per
        # (channel, node_id); a re-registration replaces it. Missing
        # version/build reports as UNKNOWN so an old node stays visible.
        version = node_version if node_version else UNKNOWN
        build = build_id if build_id else UNKNOWN
        self._census[(channel, node_id)] = {
            "node_id": node_id, "version": version, "build": build, "q": q}
        log_event("hub.node_join", channel=channel, node_id=node_id,
                  version=version, build=build,
                  active=len(self._census_for(channel)))
        # §9.2: a successful (re-)registration replaces the key and resets
        # the seq state for that (channel, node_id) — a new key is a new
        # session, so a restarted node (fresh keypair, seq back at 1) is
        # not locked out by the previous session's high-water mark.
        self._last_seq.pop((channel, node_id), None)
        if self.spool is not None:
            # Store-and-forward drain (ROADMAP A1): everything spooled for
            # this node since its cursor lands in its inbox, FIFO, now.
            for frame in self.spool.pending_for(channel, node_id):
                q.put(frame)
        return q

    def leave(self, channel: int, node_id: str, q) -> bool:
        """Drop one subscription (F-316-1); return True when removed.

        Identity-guarded: the removal applies ONLY while the map entry
        still maps to ``q`` — a re-registration replaced the queue, so a
        stale-connection cleanup must never drop the NEW subscription.
        Idempotent: a missing or already-replaced entry is a no-op
        (returns False). Channel bookkeeping (keys, attestation, bans,
        seq state, spool cursors) is untouched — the node may rejoin
        later; a spool cursor drain still redelivers its backlog.
        """
        subs = self._subs.get(channel)
        if subs is None or subs.get(node_id) is not q:
            return False
        del subs[node_id]
        if not subs:
            self._subs.pop(channel, None)
        # Census parity (item 8): the leaving node leaves the census too,
        # under the same identity guard (a stale cleanup never drops the
        # current entry of a re-registered node).
        entry = self._census.get((channel, node_id))
        if entry is not None and entry["q"] is q:
            del self._census[(channel, node_id)]
        log_event("hub.leave", channel=channel, node_id=node_id)
        log_event("hub.node_leave", channel=channel, node_id=node_id,
                  active=len(self._census_for(channel)))
        log_event("hub.census", channel=channel, nodes=self.census(channel))
        return True

    def public_key(self, channel: int, node_id: str):
        """Return the hex public key registered for (channel, node_id), or None."""
        return self._keys.get((channel, node_id))

    def attestation(self, channel: int, node_id: str):
        """Return the §9.4 attestation record for (channel, node_id).

        ``(public_key_hex, vocab_sha256)``, or None if that pair never
        joined. The audit root (spec v0.3 §9.4): pinned file (sha256) →
        registry entry (vocab_sha256, channel) → this record → per-frame
        signature (the §8.2 check set verifies against the key recorded
        here). ``vocab_sha256`` is None for 3-arg (pre-§9.4) joins.
        """
        return self._attest.get((channel, node_id))

    # -- channel modes (A5.3; spec v0.3 §9.1/§10) ------------------------
    def set_channel_mode(self, channel: int, mode: str) -> None:
        """Set the enforcement mode for one channel.

        "strict" (ROADMAP A5.3 wording; spec §9.1 calls it "auth" — both
        are accepted and normalize to "strict", as on the node side)
        requires 0x02 signed manifests passing the full §8.2 check set.
        "legacy" keeps exact 0x01 behavior (self-declared sender, advisory
        seq, ban list only — the §10 compat window). Default: "legacy".
        """
        if mode in ("strict", "auth"):
            self._channel_modes[channel] = "strict"
        elif mode == "legacy":
            self._channel_modes[channel] = "legacy"
        else:
            raise ValueError(
                f"unknown channel mode {mode!r} (expected strict|auth|legacy)")

    def channel_mode(self, channel: int) -> str:
        """Return the current enforcement mode for a channel ("legacy" unless set)."""
        return self._channel_modes.get(channel, "legacy")

    # -- bans ----------------------------------------------------------
    def banned(self, channel: int, node_id: str) -> bool:
        """Return True if node_id is banned on channel."""
        return (channel, node_id) in self._bans

    def ban_record(self, channel: int, node_id: str):
        """Return the BanRecord for (channel, node_id), or None."""
        return self._bans.get((channel, node_id))

    def apply_ban(self, record: BanRecord) -> None:
        """Apply a quorum-signed ban record (signatures pre-verified by caller)."""
        self._bans[(record.channel, record.target)] = record
        self._subs.get(record.channel, {}).pop(record.target, None)
        # Census parity (item 8): a banned node is not an active node.
        self._census.pop((record.channel, record.target), None)
        log_event("hub.ban_applied", target=record.target, channel=record.channel,
                  quorum=list(record.quorum), reason=record.reason,
                  issued_at=record.issued_at)

    # -- strict-channel enforcement (A5.3; spec v0.3 §8.2/§9.3) -----------
    def _enforce_strict(self, frame) -> None:
        """Run the full §8.2 check set on one frame for a strict channel.

        Raises StrictChannelError on the first failure; advances the §9.3
        seq high-water mark ONLY when the frame is accepted.

        Check order is the spec's: version → registered key → signature →
        seq. (The ban list is checked before this method — unchanged.
        §8.2 step 4 keeps the ban check "unchanged", not reordered.)
        """
        ch, sender = frame.channel, frame.sender

        def reject(reason: str, message: str):
            self.rejected.append((sender, ch, reason))
            log_event("hub.publish_rejected", level="WARNING", sender=sender,
                      channel=ch, seq=frame.seq, reason=reason,
                      channel_mode="strict")
            raise StrictChannelError(reason, message)

        # 1. version — only 0x02 signed manifests on strict channels (§9.1)
        if frame.version != VERSION_V2:
            reject("unsigned",
                   f"unsigned (0x01) frame from {sender!r} on strict channel {ch}")
        # 2. key — the sender must be registered (§8.2 step 2, §9.2)
        key = self._keys.get((ch, sender))
        if key is None:
            reject("unregistered",
                   f"no registered key for {sender!r} on strict channel {ch}")
        # 3. signature — Ed25519 over the exact transmitted prefix (§8.2)
        if not _verify_frame_signature(key, frame):
            reject("bad_signature",
                   f"bad signature from {sender!r} on channel {ch} seq {frame.seq}")
        # 4. seq — monotonic per (channel, sender); stale/replay rejected (§9.3)
        last = self._last_seq.get((ch, sender))
        if last is not None and frame.seq <= last:
            reject("replay",
                   f"stale seq {frame.seq} (last accepted {last}) from "
                   f"{sender!r} on channel {ch} — replay/reorder rejected")
        self._last_seq[(ch, sender)] = frame.seq

    # -- transport ------------------------------------------------------
    def publish(self, frame) -> int:
        """Deliver frame to all channel subscribers except the sender.

        Returns the number of deliveries. Raises PermissionError for
        banned senders (and records the rejection). When a spool is
        configured, the frame is appended to the channel log first and
        live recipients' cursors are advanced past it (no duplicates on
        rejoin); banned senders are rejected before anything is spooled.

        Strict channels (A5.3): when ``channel_mode(channel) == "strict"``,
        the frame must additionally pass the full §8.2 check set (0x02
        version, registered key, valid Ed25519 signature, monotonic seq)
        — failures raise StrictChannelError and are recorded, again before
        anything is spooled or delivered. Legacy channels (the default)
        keep the behavior above unchanged (§10 compat window).
        """
        if self.banned(frame.channel, frame.sender):
            self.rejected.append((frame.sender, frame.channel, "banned"))
            log_event("hub.publish_rejected", level="WARNING", sender=frame.sender,
                      channel=frame.channel, seq=frame.seq, reason="banned")
            raise PermissionError(
                f"node {frame.sender!r} is banned on channel {frame.channel}")
        if self.channel_mode(frame.channel) == "strict":
            self._enforce_strict(frame)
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
                  seq=frame.seq, deliveries=n, spool_index=index,
                  active=len(self._census_for(frame.channel)))
        return n

    def channels(self) -> dict:
        """Snapshot the live subscriptions as {channel: [node_id, ...]}."""
        return {ch: list(subs) for ch, subs in self._subs.items()}

    # -- active-node census (owner instruction 7784316117 §2) --------------
    def _census_for(self, channel: int) -> list:
        """Return the live census entries of one channel, sorted by node id."""
        return [self._census[(ch, nid)]
                for (ch, nid) in sorted(self._census) if ch == channel]

    def census(self, channel: int | None = None) -> dict:
        """Return the active-node census: {channel: {...}} (item 8-10).

        Per channel the record carries ``count`` (the number of live
        nodes) and ``nodes`` — one entry per live node with ``node_id``,
        the reported ``version`` and ``build``, or ``"unknown"`` when the
        node reported neither (item 12: an old node stays joinable and
        stays visible). Pass ``channel`` to read one channel only.

        The census counts LIVE subscriptions — the same set ``channels()``
        returns and the same set ``publish`` counts a delivery for. A node
        that disconnects leaves both (F-316-1 cleanup), so the census never
        over-reports after a crash.
        """
        out = {}
        channels = set(self._subs) | {k[0] for k in self._census}
        for ch in sorted(channels):
            if channel is not None and ch != channel:
                continue
            nodes = [{"node_id": e["node_id"], "version": e["version"],
                      "build": e["build"]} for e in self._census_for(ch)]
            out[ch] = {"count": len(nodes), "nodes": nodes}
        return out

    def node_info(self, channel: int, node_id: str):
        """Return the census record of one live node, or None."""
        entry = self._census.get((channel, node_id))
        if entry is None:
            return None
        return {"node_id": entry["node_id"], "version": entry["version"],
                "build": entry["build"]}
