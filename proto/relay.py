"""Store-and-forward relay between two local nodes — opt-in, loopback-only.

Owner instruction OD-CONT (#38 comment 7848147898) item 3 reserves this
increment: "alpha.8 — relay prototype, opt-in only: store-and-forward relay
between two local nodes; behind an explicit opt-in flag; loopback/dual-port
only; no public deployment". Tracker GMND/token-transport#19 records the
shape choice (Shape B — relay as passthrough, per ``docs/relay-design.md``
section 5). The wire format is UNCHANGED: the relay reuses the ``ottp-hub/1``
JSONL carrier and the ``0x02`` signed-manifest frame format byte-for-byte
(see ``docs/protocol-versioning.md``).

Topology (the alpha.8 prototype shape — Shape B, relay as passthrough)
----------------------------------------------------------------------
The relay sits BETWEEN the two local sides on loopback and holds NO trust:

    feed client (node A side) --(relay method)--> RELAY --(publish)-->
    the EGRESS PEER named by --relay-to (a normal ``ottp up`` hub where
    node B lives, or another relay)

An ingress client speaks the SAME JSONL dialect the hub process speaks
(``hello`` handshake, ``relay`` submit one frame hex, ``status``
observability), so ``proto.transport.HubClient`` feeds it unchanged. Every
accepted frame runs the relay pipeline — watermark, pin admission, spool
append — and is then forwarded to the egress peer through the peer's
ORDINARY ``publish`` method: the peer re-enforces the frame with its FULL
check set (design section 2.4 — the relay holds no trust, never signs,
never vouches; the hub code is UNTOUCHED). A frame the peer would reject
is rejected THERE, loud. The two local nodes keep joining their own hubs
exactly as today; the relay cross-feeds the two sides (the operator-side
feed shape of ``docs/second-node-guide.md`` section B, automated).

Replay protection (design section 3 — three layers)
---------------------------------------------------
1. Frame-level (shipped): the ``0x02`` manifest binds ``seq`` into the
   signature; the destination hub keeps its per-sender monotonic check
   (SPEC.md section 9.3) — a replay fails there.
2. Relay-level (this module): the relay records ``(channel, sender) ->
   highest seq spooled`` in its state dir (``watermarks.json`` — same
   durability lineage as the spool). A frame at or below the high-water
   mark is dropped at the relay (``relay_replay``) BEFORE it is spooled
   or forwarded: bounded work, no duplicate forwarding after a restart.
   The watermark is an OPTIMIZATION and a bound, NOT a security control:
   even when it is wiped, layer 1 still rejects the replay (the tests pin
   BOTH layers).
3. Node-level (unchanged): node spool cursors stay local (design section
   4) — the relay never reads or advances any node's cursor.

Pin admission (design section 2.2)
----------------------------------
The relay admits a frame on a channel only if its OWN registry has an
entry for that channel AND — when a reference pin table is configured
(``--pin-registry``, the file-distribution form of the destination's pins)
— the relay's ``vocab_sha256`` for the channel EQUALS the reference's. A
channel the relay cannot verify locally, or a pin that diverges from the
reference, is refused (reason ``pin_mismatch``) and logged: refuse, never
forward across a pin gap. G6 (signed registry) stays open; this prototype
assumes no signed registry exists.

Durability and re-drain (design section 3.2 lineage)
----------------------------------------------------
Every accepted frame is appended to the relay's OWN spool (the proven A1
primitive, ``proto/spool.py``) BEFORE it is forwarded. The egress peer is
the spool's single consumer (cursor key ``relay-peer``); a successful
forward marks that entry delivered, so a relay restart re-drains exactly
what the peer has not yet taken — a restart mid-stream loses nothing, and
the drain stays FIFO by log index.

Usage
-----
Relay process (``--relay-to`` is REQUIRED — the opt-in flag)::

    python -m proto.relay --relay-to 127.0.0.1:8800 --state-dir .relay-state
    # prints one ready line: "relay listening on HOST:PORT"
    # (--port 0 = OS-assigned; the chosen port lands in the ready line)

Security posture: loopback-only test infrastructure (same posture as
``proto.transport``); the relay authenticates nobody and trusts nothing —
enforcement stays receiver-side, signing stays client-side. Do not bind to
a non-loopback interface: the startup validation refuses to.

Limitations (deliberately minimal for the prototype): one egress peer per
relay (``--relay-to``); the ingress side is operator-mediated; no hub-to-
hub sync (``spec/sync-draft.md`` sections 4-6 stay deferred, 7784316117);
no signed relay packets (G6); no peer cursors (node cursors only, local).
"""
from __future__ import annotations

import argparse
import ipaddress
import json
import os
import queue
import socket
import threading
from pathlib import Path

from .registry import Registry
from .spool import Spool
from .ttlog import log_event
from .transport import (DEFAULT_HOST, PROTOCOL, HubClient, TransportError,
                        parse_hub_addr, wire_hex_to_frame)

#: Prefix of the line the relay process prints when it is ready.
RELAY_READY_PREFIX = "relay listening on "
#: Default state directory name (watermarks + relay spool live inside).
DEFAULT_STATE_DIR = ".relay-state"
#: The relay spool's single consumer: the egress peer link (design §3.2).
PEER_CONSUMER = "relay-peer"
_NL = chr(10)  # the JSONL line separator (kept explicit, never escaped)


class RelayError(RuntimeError):
    """Relay failure: bad configuration or a refused (non-loopback) address."""


def is_loopback(addr: str) -> bool:
    """Return True when ``addr`` is a loopback IPv4/IPv6 literal.

    Used by the startup validation: the relay binds and reaches LOOPBACK
    addresses only (OD-CONT item 3: "loopback/dual-port only"). Hostname
    forms (``localhost``) resolve and are accepted only when the resolved
    addresses are all loopback.
    """
    text = str(addr).strip()
    try:
        return ipaddress.ip_address(text).is_loopback
    except ValueError:
        pass
    try:
        infos = socket.getaddrinfo(text, None)
    except OSError:
        return False
    if not infos:
        return False
    return all(ipaddress.ip_address(info[4][0]).is_loopback for info in infos)


def _loopback_or_raise(label: str, addr: str) -> str:
    """Validate one address for loopback-only operation; raise otherwise.

    The refusal message stays ASCII: it is operator-facing text that can
    cross a subprocess pipe on any code page (the Windows cp1252 stderr
    cannot carry a non-ASCII byte without a decode error).
    """
    if not is_loopback(addr):
        raise RelayError(
            f"{label} {addr!r} is not a loopback address -- the alpha.8 "
            "relay is loopback/dual-port only (OD-CONT item 3; no public "
            "deployment)")
    return addr


class Watermarks:
    """Per-(channel, sender) highest-seq-spool state, durably stored.

    Layer 2 of the relay's replay protection (design section 3). The file
    lives under the relay state dir with the same durability rule as the
    spool (atomic replace; ``proto/spool.py`` lineage). The watermark is
    an optimization and a bound, NOT a security control: even when it is
    wiped, the destination hub's layer-1 seq check still rejects the
    replay (pinned by the alpha.8 tests).
    """

    def __init__(self, path):
        """Create the watermark store at ``path`` (parent created)."""
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._marks: dict = {}
        if self.path.exists():
            try:
                data = json.loads(self.path.read_text(encoding="utf-8"))
            except (json.JSONDecodeError, OSError):
                data = {}
            if isinstance(data, dict):
                self._marks = {str(k): int(v) for k, v in data.items()
                               if isinstance(v, int)}

    def _key(self, channel: int, sender: str) -> str:
        return f"{channel}:{sender}"

    def highest(self, channel: int, sender: str) -> int:
        """Return the high-water seq for (channel, sender) (0 = none)."""
        with self._lock:
            return self._marks.get(self._key(channel, sender), 0)

    def advance(self, channel: int, sender: str, seq: int) -> bool:
        """Record ``seq`` when it is above the current mark; return True."""
        with self._lock:
            key = self._key(channel, sender)
            if seq <= self._marks.get(key, 0):
                return False
            self._marks[key] = seq
            tmp = self.path.with_suffix(".tmp")
            with open(tmp, "w", encoding="utf-8") as fh:
                json.dump(self._marks, fh, sort_keys=True)
                fh.flush()
            os.replace(tmp, self.path)
            return True

    def delete(self) -> None:
        """Delete the store file and the in-memory marks (test surface)."""
        with self._lock:
            self._marks = {}
            try:
                self.path.unlink()
            except OSError:
                pass


def _load_ref_pins(pin_registry_path):
    """Load the reference pin table {channel: vocab_sha256} or None.

    The file-distribution form of the destination's pins (design section
    2.3): a registry document whose per-family ``vocab_sha256`` the relay's
    own pins must EQUAL for admission. ``None`` (no path) disables the
    reference comparison — admission then checks channel existence in the
    relay's own registry only.
    """
    if pin_registry_path is None:
        return None
    doc = json.loads(Path(pin_registry_path).read_text(encoding="utf-8"))
    pins: dict = {}
    for entry in doc.get("families", {}).values():
        pins[int(entry["channel"])] = str(entry.get("vocab_sha256", "")).lower()
    return pins


class Relay:
    """Store-and-forward core: watermark -> pin admission -> spool -> peer.

    One relay instance owns: its registry (the pin table it admits
    channels against), its spool (durability), its watermarks (layer-2
    replay bound), and the egress peer link (where accepted frames go).
    Frames enter via ``submit``; every accepted frame is spooled first,
    then the spool is drained FIFO toward the peer (the peer is the
    spool's single consumer). The relay never inspects content beyond the
    routing fields and never signs anything.
    """

    def __init__(self, state_dir, registry_path=None, pin_registry_path=None,
                 peer_addr=None, spool=None, watermarks=None):
        """Create a relay; ``state_dir`` holds watermarks + relay spool.

        ``peer_addr`` is the egress peer address (``HOST:PORT``, the
        ``--relay-to`` value): accepted frames are forwarded there through
        the peer's ordinary ``publish`` method. ``pin_registry_path`` is
        the OPTIONAL reference pin table (design section 2.3).
        """
        self.state_dir = Path(state_dir)
        self.state_dir.mkdir(parents=True, exist_ok=True)
        self.registry = Registry(registry_path)
        self.ref_pins = _load_ref_pins(pin_registry_path)
        self.spool = spool if spool is not None else Spool(
            self.state_dir / "spool",
            # alpha.9 Stage-3 dogfood: tag the relay's OWN spool telemetry
            # so an evidence-set aggregator can tell it apart from hub
            # spools (additive telemetry field; behavior unchanged).
            telemetry_tag={"relay": True})
        self.watermarks = watermarks if watermarks is not None else Watermarks(
            self.state_dir / "watermarks.json")
        self.peer_addr = peer_addr
        self._peer = None
        self._peer_lock = threading.Lock()
        self._drain_lock = threading.Lock()
        self._stopped = threading.Event()
        self.counters = {"spooled": 0, "forwarded": 0, "replay_drop": 0,
                         "pin_refused": 0, "peer_rejected": 0}

    # -- pin admission ----------------------------------------------------
    def channel_pin(self, channel: int):
        """Return this relay's registry vocab pin for ``channel`` or None."""
        for fam in self.registry.families().values():
            if fam.channel == int(channel):
                return fam.vocab_sha256 or None
        return None

    def admit(self, frame):
        """Return None when the frame passes, else the refusal reason.

        Admission check (design section 2.2): the channel must exist in
        the relay's own registry AND — when a reference pin table is
        configured — the relay's ``vocab_sha256`` for the channel must
        EQUAL the reference's. A channel the relay cannot verify locally,
        or a pin that diverges from the reference, is refused — never
        forwarded across a pin gap.
        """
        pin = self.channel_pin(frame.channel)
        if pin is None:
            return "pin_mismatch"
        if self.ref_pins is not None:
            ref = self.ref_pins.get(int(frame.channel))
            if ref is None or ref != pin:
                return "pin_mismatch"
        return None

    # -- the egress peer link ---------------------------------------------
    def _ensure_peer(self):
        """Dial the egress peer lazily; return the client or None.

        A peer that is not up yet is retried on the next submit/redrain
        (the relay can start before the peer hub; the frames stay pending
        in the spool until the peer appears).
        """
        if self._stopped.is_set() or self.peer_addr is None:
            return None
        with self._peer_lock:
            if self._peer is not None:
                return self._peer
            host, port = parse_hub_addr(self.peer_addr)
            try:
                self._peer = HubClient.connect(host, port)
            except (TransportError, OSError, ValueError) as e:
                log_event("relay.peer_connect_deferred", level="WARNING",
                          addr=self.peer_addr, error=str(e))
                return None
            log_event("relay.peer_connected", addr=self.peer_addr)
            return self._peer

    def _drop_peer(self) -> None:
        """Drop a lost peer connection (the next submit/redrain redials)."""
        with self._peer_lock:
            peer = self._peer
            self._peer = None
        if peer is not None:
            try:
                peer.close()
            except Exception:  # pragma: no cover - close is best-effort
                pass

    def _deliver(self, index: int, frame):
        """Forward one spooled entry to the peer; return (outcome, reason).

        Outcomes: ``delivered`` (the peer accepted it — the spool entry is
        marked), ``rejected`` (the peer's hub POLICY rejected it — the peer
        SAW it, so the entry is consumed; ``reason`` carries the hub's
        rejection code, the destination re-enforcement of design section
        2.4), ``lost`` (the peer is unreachable — the entry stays pending
        for the next drain).
        """
        peer = self._ensure_peer()
        if peer is None:
            return "lost", None
        try:
            peer.publish(frame)
        except PermissionError as e:
            # The destination hub re-enforced and rejected (ban list,
            # strict-channel §8.2, §9.3 seq/replay). Loud, terminal for
            # this frame: the peer SAW it, so the spool entry is consumed
            # and the rejection surfaces to the ingress client (the
            # watermark is an optimization — layer 1 is the control).
            reason = getattr(e, "reason", None)
            self.counters["peer_rejected"] += 1
            log_event("relay.peer_rejected", level="WARNING",
                      channel=frame.channel, sender=frame.sender,
                      seq=frame.seq, reason=reason, error=str(e))
            self.spool.mark_delivered(frame.channel, PEER_CONSUMER, index)
            return "rejected", reason
        except (TransportError, OSError, ValueError) as e:
            log_event("relay.peer_lost", level="WARNING",
                      addr=self.peer_addr, error=str(e))
            self._drop_peer()
            return "lost", None
        self.counters["forwarded"] += 1
        self.spool.mark_delivered(frame.channel, PEER_CONSUMER, index)
        log_event("relay.forwarded", channel=frame.channel,
                  sender=frame.sender, seq=frame.seq, index=index)
        return "delivered", None

    # -- the pipeline -----------------------------------------------------
    def submit(self, frame_hex: str, source: str) -> dict:
        """Run one frame through watermark -> admission -> spool -> drain.

        ``frame_hex`` is the canonical wire encoding (the transport's
        frame-hex contract). Returns a result dict ``{"status": ...}``:
        ``accepted`` / ``relay_replay`` / ``pin_mismatch`` /
        ``peer_rejected`` (the destination hub's layer-1 rejection, with
        its ``reason``) / ``malformed``. ``source`` labels the origin for
        logs.
        """
        try:
            frame = wire_hex_to_frame(frame_hex)
        except ValueError as e:
            log_event("relay.malformed", level="WARNING", source=source,
                      error=str(e))
            return {"status": "malformed", "error": str(e)}
        ch, sender, seq = frame.channel, frame.sender, frame.seq

        # Layer 2 — the relay watermark (design section 3). Drop BEFORE
        # spooling or forwarding: bounded work, no duplicate forwarding
        # after a relay restart. An optimization and a bound, NOT a
        # security control — layer 1 still rejects a replay downstream.
        if seq <= self.watermarks.highest(ch, sender):
            self.counters["replay_drop"] += 1
            log_event("relay.replay_drop", level="WARNING", channel=ch,
                      sender=sender, seq=seq, source=source,
                      watermark=self.watermarks.highest(ch, sender))
            return {"status": "relay_replay", "channel": ch, "sender": sender,
                    "seq": seq}

        # Pin admission (design section 2.2) — refuse, never forward
        # across a pin gap.
        reason = self.admit(frame)
        if reason is not None:
            self.counters["pin_refused"] += 1
            log_event("relay.pin_refused", level="WARNING", channel=ch,
                      sender=sender, seq=seq, reason=reason, source=source)
            return {"status": reason, "channel": ch, "sender": sender,
                    "seq": seq}

        # Durability FIRST (design section 3.2 lineage): spool append,
        # then watermark, then the FIFO drain toward the peer.
        index = self.spool.append(ch, frame)
        self.watermarks.advance(ch, sender, seq)
        self.counters["spooled"] += 1
        log_event("relay.spooled", channel=ch, sender=sender, seq=seq,
                  index=index, source=source)
        with self._drain_lock:
            delivered, peer_reject = self._drain_locked()
        if peer_reject is not None:
            # The destination hub re-enforced and rejected THIS frame
            # (design section 2.4 / section 3 layer 1): surface it to the
            # ingress client. The spool entry is consumed (the peer saw
            # it), so a retry is not a silent re-forward.
            return {"status": "peer_rejected", "channel": ch,
                    "sender": sender, "seq": seq, "index": index,
                    "reason": peer_reject, "delivered": delivered,
                    "deliveries": delivered}
        return {"status": "accepted", "channel": ch, "sender": sender,
                "seq": seq, "index": index, "delivered": delivered,
                # HubClient.publish reads "deliveries" (the hub-carrier
                # contract); the relay's forward count IS the count.
                "deliveries": delivered}

    def redrain(self) -> int:
        """Drain the spool FIFO toward the peer; return the forward count.

        The egress peer is the spool's single consumer (cursor key
        ``PEER_CONSUMER``). Entries are delivered in log-index order; a
        delivered or policy-rejected entry is consumed, a ``lost`` entry
        STOPS the drain (FIFO order is preserved — a later frame never
        passes a frame the peer has not taken). Restart durability: the
        drain resumes from the cursor, so a restart mid-stream loses
        nothing (design section 3.2). The drain lock serializes concurrent
        drains (the submit path and the background retry thread).
        """
        with self._drain_lock:
            count, _reason = self._drain_locked()
            return count

    def _drain_locked(self) -> tuple:
        """Run the drain body; return (forwarded_count, rejection_reason).

        The caller must hold ``_drain_lock``. A ``lost`` peer STOPS the
        drain (FIFO order preserved); a policy ``rejected`` entry is
        consumed and its reason recorded (the first rejection wins — the
        drain stops so the rejection surfaces to the submitting client).
        """
        n = 0
        reason = None
        for path in sorted(self.spool.dir.glob("channel_*.log")):
            stem = path.name[len("channel_"):-len(".log")]
            if not stem.isdigit():
                continue
            for index, frame in self.spool.pending_indices(
                    int(stem), PEER_CONSUMER):
                outcome, rej = self._deliver(index, frame)
                if outcome == "lost":
                    return n, reason
                if outcome == "rejected":
                    reason = rej
                    return n, reason
                n += 1
        if n:
            log_event("relay.redrained", frames=n)
        return n, reason

    def status(self) -> dict:
        """Return the observability snapshot (counters + pins + peer)."""
        with self._peer_lock:
            peer_connected = self._peer is not None
        return {
            "protocol": PROTOCOL,
            "spool_dir": str(self.spool.dir),
            "counters": dict(self.counters),
            "peer": self.peer_addr,
            "peer_connected": peer_connected,
            "channels": {str(fam.channel): fam.vocab_sha256 or ""
                         for fam in self.registry.families().values()},
        }

    def stop(self) -> None:
        """Stop the relay and close the peer link (idempotent)."""
        self._stopped.set()
        self._drop_peer()


class _RelayConn:
    """One ingress client connection: request loop over the JSONL carrier.

    Methods (design section 5, Shape B): ``hello`` (protocol handshake,
    the same ``ottp-hub/1`` dialect the transport speaks), ``relay`` (one
    frame_hex through the submit pipeline), and ``status`` (observability
    snapshot). The relay holds NO subscriptions — delivery lives on the
    egress peer's side — so there is no ``join`` and no inbox here.
    """

    def __init__(self, relay: "Relay", sock, peer: str):
        """Bind the connection to the relay; open the read file + lock."""
        self.relay = relay
        self.sock = sock
        self.peer = peer
        self._file = sock.makefile("rb")
        self._write_lock = threading.Lock()

    def _send(self, obj: dict) -> None:
        """Write one JSON object as one newline-terminated line (locked)."""
        data = (json.dumps(obj, separators=(",", ":")) + _NL).encode("utf-8")
        with self._write_lock:
            self.sock.sendall(data)

    def serve(self) -> None:
        """Read requests until the client disconnects; then close."""
        log_event("relay.conn_open", addr=self.peer)
        try:
            for raw in self._file:
                line = raw.strip()
                if not line:
                    continue
                try:
                    msg = json.loads(line.decode("utf-8"))
                    if not isinstance(msg, dict):
                        raise ValueError("request line is not a JSON object")
                    rid = msg.get("id")
                except (ValueError, UnicodeDecodeError, AttributeError):
                    log_event("relay.bad_request_line", level="WARNING",
                              addr=self.peer)
                    self._send({"ok": False, "exc": "ValueError",
                                "message": "malformed JSON request line"})
                    continue
                try:
                    result = self._dispatch(msg)
                    self._send({"id": rid, "ok": True, "result": result})
                except Exception as exc:
                    self._send({"id": rid, "ok": False,
                                "exc": type(exc).__name__,
                                "message": str(exc),
                                "reason": getattr(exc, "reason", None)})
        except (OSError, ValueError):
            pass
        finally:
            try:
                self.sock.close()
            except OSError:
                pass
            log_event("relay.conn_close", addr=self.peer)

    def _dispatch(self, msg: dict):
        """Run one request method; return its result dict (may raise)."""
        method = msg.get("method")
        params = msg.get("params") or {}
        if method == "hello":
            protocol = params.get("protocol")
            if protocol != PROTOCOL:
                raise ValueError(
                    f"relay protocol mismatch: client {protocol!r} != "
                    f"{PROTOCOL!r}")
            return {"protocol": PROTOCOL, "pid": os.getpid(),
                    "relay": True}
        if method == "relay":
            return self._do_relay(params)
        if method == "status":
            return self.relay.status()
        raise ValueError(f"unknown method {method!r}")

    def _do_relay(self, params: dict) -> dict:
        """Submit one frame hex through the relay pipeline.

        A layer-2 replay, a pin refusal, or a malformed frame is reported
        as a relay ERROR (the client sees the reason); an accepted frame
        returns the pipeline result (the delivery count reflects the FIFO
        drain toward the egress peer).
        """
        result = self.relay.submit(str(params.get("frame_hex", "")),
                                   source="client")
        status = result.get("status")
        if status == "relay_replay":
            raise ValueError(
                f"relay replay rejected: seq {result.get('seq')} from "
                f"{result.get('sender')!r} on channel "
                f"{result.get('channel')} is at or below the relay "
                "watermark (layer 2)")
        if status == "pin_mismatch":
            raise ValueError(
                f"relay pin refusal: channel {result.get('channel')} is not "
                "pinned in the relay registry (design section 2.2)")
        if status == "malformed":
            raise ValueError(f"malformed frame: {result.get('error')}")
        return result


class RelayServer:
    """Threaded TCP server fronting a ``Relay`` (the relay-process core).

    ``start`` binds and begins accepting (one daemon thread per
    connection); ``port`` reports the bound port (``--port 0`` ->
    OS-assigned); ``wait`` blocks until ``stop``. The relay binds
    LOOPBACK addresses only — the startup validation in ``main`` refuses
    anything else (OD-CONT item 3: loopback/dual-port only).
    """

    def __init__(self, relay: "Relay"):
        """Create a server around one relay instance (not yet listening)."""
        self.relay = relay
        self._sock = None
        self._stopped = threading.Event()
        self._thread = None

    @property
    def port(self) -> int:
        """Return the bound port (valid after start)."""
        return self._sock.getsockname()[1]

    def start(self, host: str = DEFAULT_HOST, port: int = 0):
        """Bind host:port, listen, and start accepting connections."""
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.bind((host, port))
        sock.listen(16)
        sock.settimeout(0.5)
        self._sock = sock
        self._thread = threading.Thread(target=self._accept_loop, daemon=True,
                                        name="ottp-relay-accept")
        self._thread.start()
        log_event("relay.server_started", host=host, port=port)
        return self

    def _accept_loop(self) -> None:
        """Accept connections until stopped (0.5s poll so stop is prompt)."""
        while not self._stopped.is_set():
            try:
                sock, peer = self._sock.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            addr = f"{peer[0]}:{peer[1]}"
            threading.Thread(target=self._serve, args=(sock, addr),
                             daemon=True,
                             name=f"ottp-relay-conn-{addr}").start()

    def _serve(self, sock, addr: str) -> None:
        """Serve one connection to completion."""
        _RelayConn(self.relay, sock, addr).serve()

    def wait(self) -> None:
        """Block until ``stop`` is called (the process main loop)."""
        while not self._stopped.wait(0.5):
            pass

    def stop(self) -> None:
        """Stop accepting, close the socket, and stop the relay."""
        if self._stopped.is_set():
            return
        self._stopped.set()
        self.relay.stop()
        if self._sock is not None:
            try:
                self._sock.close()
            except OSError:
                pass


class RelayClient:
    """Thin client for the relay's ingress dialect (test + tooling surface).

    Same carrier as ``proto.transport.HubClient`` (hello handshake,
    request/response with ids) — so a test or an operator-side feed drives
    the relay exactly like a node drives a hub. Single-threaded clients
    are the design case; there is no inbox (the relay holds no
    subscriptions — delivery lives on the egress peer's side).
    """

    def __init__(self, sock, addr: str):
        """Wrap a connected socket and start the reader thread."""
        self._sock = sock
        self.addr = addr
        self._file = sock.makefile("rb")
        self._write_lock = threading.Lock()
        self._pend_lock = threading.Lock()
        self._pending: dict = {}
        self._next_id = 0
        self._closed = False
        self.hello = None
        self._reader = threading.Thread(target=self._read_loop, daemon=True,
                                        name=f"ottp-relay-client-{addr}")
        self._reader.start()

    @classmethod
    def connect(cls, host: str, port: int, timeout: float = 10.0):
        """Connect to a relay process and complete the hello handshake."""
        try:
            sock = socket.create_connection((host, port), timeout=timeout)
        except OSError as e:
            raise TransportError(
                f"cannot connect to relay at {host}:{port}: {e}") from e
        sock.settimeout(None)
        client = cls(sock, f"{host}:{port}")
        try:
            hello = client.call("hello", {"client": "ottp",
                                          "protocol": PROTOCOL},
                                timeout=timeout)
        except BaseException:
            client.close()
            raise
        if hello.get("protocol") != PROTOCOL:
            client.close()
            raise TransportError(
                f"relay protocol mismatch: server {hello.get('protocol')!r} "
                f"!= client {PROTOCOL!r}")
        client.hello = hello
        log_event("relay.client_connect", addr=client.addr)
        return client

    # -- plumbing ----------------------------------------------------------
    def _send_line(self, obj: dict) -> None:
        """Write one JSON object as one newline-terminated line (locked)."""
        data = (json.dumps(obj, separators=(",", ":")) + _NL).encode("utf-8")
        with self._write_lock:
            self._sock.sendall(data)

    def call(self, method: str, params: dict | None = None,
             timeout: float = 30.0) -> dict:
        """Send one request and return its result; raise on relay error."""
        if self._closed:
            raise TransportError(f"connection to relay {self.addr} is closed")
        with self._pend_lock:
            self._next_id += 1
            rid = self._next_id
            wait_q = queue.Queue()
            self._pending[rid] = wait_q
        try:
            self._send_line({"id": rid, "method": method,
                             "params": params or {}})
            try:
                msg = wait_q.get(timeout=timeout)
            except queue.Empty:
                raise TransportError(
                    f"timeout ({timeout}s) waiting for {method!r} response "
                    f"from relay {self.addr}") from None
        except OSError as e:
            raise TransportError(
                f"connection error during {method!r} on {self.addr}: {e}"
            ) from e
        finally:
            with self._pend_lock:
                self._pending.pop(rid, None)
        if not msg.get("ok"):
            raise ValueError(f"relay {method!r} failed: {msg.get('message')}")
        return msg.get("result") or {}

    def _read_loop(self) -> None:
        """Reader thread: dispatch responses to waiters (no delivers here)."""
        try:
            for raw in self._file:
                line = raw.strip()
                if not line:
                    continue
                try:
                    msg = json.loads(line.decode("utf-8"))
                except (ValueError, UnicodeDecodeError):
                    log_event("relay.bad_line", addr=self.addr,
                              level="WARNING")
                    continue
                with self._pend_lock:
                    wait_q = self._pending.get(msg.get("id"))
                if wait_q is not None:
                    wait_q.put(msg)
        except (OSError, ValueError):
            pass
        finally:
            self._closed = True
            log_event("relay.client_reader_end", addr=self.addr)

    # -- relay API slice ---------------------------------------------------
    def relay_frame(self, frame_hex: str) -> dict:
        """Submit one wire-hex frame; return the relay result dict."""
        return self.call("relay", {"frame_hex": frame_hex})

    def status(self) -> dict:
        """Return the relay's observability snapshot."""
        return self.call("status")

    def close(self) -> None:
        """Close the connection (idempotent); the reader thread ends."""
        if self._closed:
            return
        self._closed = True
        try:
            self._sock.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
        try:
            self._sock.close()
        except OSError:
            pass

    def __enter__(self):
        """Context-manager entry: return self."""
        return self

    def __exit__(self, *exc):
        """Context-manager exit: close the connection."""
        self.close()
        return False


def build_parser() -> argparse.ArgumentParser:
    """Build the relay-process argument parser."""
    ap = argparse.ArgumentParser(
        prog="python -m proto.relay",
        description=(
            "Run the OTTP store-and-forward relay as its own localhost "
            "process (alpha.8, opt-in — tracker tt#19). Loopback-only; "
            "the relay holds no trust: watermark + pin admission + "
            "spool + forward to the egress peer. Wire format unchanged; "
            "the peer re-enforces every relayed frame with its full check "
            "set."),
    )
    ap.add_argument("--host", default=DEFAULT_HOST, metavar="HOST",
                    help="bind address (default: 127.0.0.1 — loopback-only)")
    ap.add_argument("--port", type=int, default=0, metavar="PORT",
                    help="TCP port to listen on (0 = OS-assigned; the "
                         "chosen port is printed in the ready line)")
    ap.add_argument("--relay-to", required=True, metavar="HOST:PORT",
                    help="THE OPT-IN FLAG: the egress peer address "
                         "(loopback only; validated at startup) — a normal "
                         "ottp hub where the destination node lives, or "
                         "another relay. Without it the relay does not run.")
    ap.add_argument("--state-dir", default=DEFAULT_STATE_DIR, metavar="PATH",
                    help="relay state directory (watermarks + relay spool; "
                         "default: .relay-state)")
    ap.add_argument("--registry", default=None, metavar="PATH",
                    help="registry document for pin admission (default: "
                         "the resolved registry — bundled baseline when no "
                         "checkout is present)")
    ap.add_argument("--pin-registry", default=None, metavar="PATH",
                    help="OPTIONAL reference pin table (the "
                         "distribution form of the destination's pins, "
                         "design section 2.3): when set, admission also "
                         "requires the relay's pin for each channel to "
                         "EQUAL the reference's (pin_mismatch otherwise)")
    return ap


def main(argv=None) -> int:
    """Relay-process entry point: validate, bind, print the ready line.

    Prints exactly one line ``relay listening on HOST:PORT`` once ready
    (scripts and tests parse it), then serves until interrupted. Exit
    code 0 on clean shutdown; 2 on a refused (non-loopback) address.
    """
    args = build_parser().parse_args(argv)
    _loopback_or_raise("relay listen host", args.host)
    peer_host, _peer_port = parse_hub_addr(args.relay_to)
    _loopback_or_raise("relay --relay-to host", peer_host)
    try:
        relay = Relay(args.state_dir, registry_path=args.registry,
                      pin_registry_path=args.pin_registry,
                      peer_addr=args.relay_to)
    except ValueError as e:
        raise SystemExit(f"proto.relay: {e}") from e
    server = RelayServer(relay).start(args.host, args.port)
    print(f"{RELAY_READY_PREFIX}{args.host}:{server.port}", flush=True)
    try:
        server.wait()
    except KeyboardInterrupt:
        pass
    finally:
        server.stop()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
