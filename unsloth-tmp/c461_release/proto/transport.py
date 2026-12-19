"""Loopback JSONL transport — the hub as its own process (issue #68, B3-(a)).

Stage-0 local test infrastructure (OC-1; ROADMAP v3 "B3-(a)"): the hub runs
as an INDEPENDENT process and CLI clients connect over a localhost transport,
so two real CLI processes can exchange tokens through a hub that is not
inside either of them. This is explicitly NOT "proven in real operation"
evidence and NOT a relay network — spec gap G3 stays open.

Wire shape (protocol ``ottp-hub/1``)
------------------------------------
JSONL over a loopback TCP connection: exactly one JSON object per line,
UTF-8, newline-delimited, flushed per line. Requests carry a client-chosen
``id`` that the response echoes:

    client -> hub   {"id": 1, "method": "join", "params": {...}}
    hub -> client   {"id": 1, "ok": true, "result": {...}}
    hub -> client   {"id": 1, "ok": false, "exc": "StrictChannelError",
                     "message": "...", "reason": "unsigned"}
    hub -> client   {"deliver": "<wire-hex>"}      (unsolicited push)

Methods: ``hello`` (protocol handshake), ``join`` (register + spool drain;
optional ``node_version``/``build_id` census fields — instruction 7784316117
§2), ``publish`` (route one frame), ``mode`` (set a channel mode), ``attest``
(read the §9.4 attestation record), ``status`` (hub observability snapshot
including the active-node census).

Frame bytes are UNCHANGED: a ``publish``/``deliver`` payload is the hex of
the frame's canonical wire encoding — the exact bytes ``proto.framing``
puts on any wire (v0.1 body, or v0.2 body + sig_len + 64-byte signature;
the same record format the spool uses). The transport is a carrier, not a
new protocol: signing stays client-side, and enforcement (ban list,
strict-channel §8.2 check set, §9.3 seq, §9.4 attestation record) stays
hub-side inside the real ``proto.hub.Hub`` — security semantics identical
to the in-process hub. The spool is reused as-is (``--spool-dir``), so
offline delivery and drain-across-hub-restart work over the transport.

Usage
-----
Hub process::

    python -m proto.transport --host 127.0.0.1 --port 8765 --spool-dir .spool
    # prints one ready line: "hub listening on 127.0.0.1:8765"
    # (--port 0 = OS-assigned; the chosen port lands in the ready line)

CLI clients::

    ottp --hub 127.0.0.1:8765 run join node.json send "hello" ...

Library::

    from proto.transport import HubClient
    hub = HubClient.connect("127.0.0.1", 8765)
    node = Node.join("node.json", registry, hub)   # duck-typed: Node unchanged

Security posture: binds to 127.0.0.1 by default and is documented as
localhost-only test infrastructure; there is no transport authentication —
node identity rides in the signed frames exactly as in-process (a join is
operator-mediated, spec v0.3 §9.2). Do not bind to a non-loopback
interface: network transport is Stage-1 scope with its own join-rotation
requirements (§9.2 "future network transport MUST ...").

Limitations (deliberately minimal for B3-(a)): one join per connection
(the CLI/MCP server join once per process; a re-join on the same
connection replaces the pushed inbox), no ban-complaint flow over the
wire (moderation stays in-process), and a client that dies leaves its
hub-side registration until re-join or hub restart. Note the spool's
at-least-once guarantee covers receivers that were NOT subscribed when
a frame was published: frames published to a subscriber whose
connection has died are consumed into that dead connection (delivery
acknowledgements are Stage-1 scope, not B3-(a)).
"""
from __future__ import annotations

import argparse
import json
import os
import queue
import socket
import threading

from .framing import (VERSION_V2, Frame, decode_frame, encode_frame,
                      encode_frame_v2)
from .hub import Hub, StrictChannelError
from .ttlog import log_event

#: Protocol version of the hub JSONL dialect (hello handshake checks it).
PROTOCOL = 1
#: Default bind address — localhost-only test infrastructure (OC-1).
DEFAULT_HOST = "127.0.0.1"
#: Prefix of the one line the hub process prints when it is ready.
READY_PREFIX = "hub listening on "
#: Default per-call response timeout (seconds) for HubClient.call.
CALL_TIMEOUT = 30.0

_NL = chr(10)  # the JSONL line separator (kept explicit, never escaped)


class TransportError(RuntimeError):
    """Localhost-transport failure: connect, closed connection, or timeout.

    Raised by ``HubClient`` machinery itself (never by hub policy — policy
    failures are re-raised as the hub's own exception types so callers that
    only know the in-process contract keep working).
    """


def parse_hub_addr(addr: str) -> tuple:
    """Split a hub address into (host, port); ValueError on bad shape.

    Accepts "HOST:PORT" and a URL form ("ws://HOST:PORT", "wss://HOST",
    "http://HOST:PORT", "https://HOST") — the public-forum deployment
    URL is pasteable (issue #3 turnkey setup). The port splits off at
    the LAST colon (an IPv6 literal may contain colons); a URL without
    an explicit port uses 80 (http) or 443 (https/wss). The port must
    be an integer 0-65535 and the host non-empty.
    """
    text = str(addr).strip()
    scheme = None
    low = text.lower()
    for prefix, default_port in (("wss://", 443), ("ws://", 80),
                                 ("https://", 443), ("http://", 80)):
        if low.startswith(prefix):
            scheme = prefix
            text = text[len(prefix):]
            break
    if scheme is not None:
        text = text.rstrip("/")
        host, sep, port_s = text.rpartition(":")
        if sep and port_s.isdigit() and host:
            port = int(port_s)
        else:
            host, port_s = text, ""
            port = 443 if scheme in ("wss://", "https://") else 80
        if not host:
            raise ValueError(f"hub address {addr!r} has no host")
    else:
        host, sep, port_s = text.rpartition(":")
        if not sep or not host or not port_s:
            raise ValueError(
                f"hub address {addr!r} must be HOST:PORT "
                "(e.g. 127.0.0.1:8765) or a URL "
                "(e.g. wss://ottp.example:8765)")
        try:
            port = int(port_s)
        except ValueError:
            raise ValueError(
                f"hub address {addr!r}: port {port_s!r} is not a number") from None
    if not 0 <= port <= 65535:
        raise ValueError(f"hub address {addr!r}: port out of range (0-65535)")
    return host, port


def frame_to_wire_hex(frame) -> str:
    """Return the frame's canonical wire encoding as hex (version-aware).

    The byte-stability pin of the transport: a v0.2 signed manifest keeps
    its version byte AND trailing signature, a v0.1 frame keeps the legacy
    encoding — the same record format ``proto.spool`` writes, so what a
    peer decodes is bit-exact with what was published.
    """
    if frame.version == VERSION_V2:
        return encode_frame_v2(frame.channel, frame.sender, frame.seq,
                               frame.tokens, frame.signature).hex()
    return encode_frame(frame.channel, frame.sender, frame.seq,
                        frame.tokens).hex()


def wire_hex_to_frame(text: str) -> Frame:
    """Decode hex wire text back into a Frame (ValueError on bad hex/body)."""
    try:
        return decode_frame(bytes.fromhex(str(text)))
    except ValueError as e:  # FrameError IS a ValueError; bad hex too
        raise ValueError(f"frame wire-hex is malformed: {e}") from e


_ERROR_CLASSES = {"PermissionError": PermissionError,
                  "ValueError": ValueError, "KeyError": KeyError,
                  "OSError": OSError, "TypeError": TypeError,
                  "RuntimeError": RuntimeError}


def _rebuild_error(payload: dict):
    """Rebuild the hub-side exception from an error response (client side).

    The exc NAME matters, not just the message: ``StrictChannelError`` is
    re-raised as that class (with its ``reason`` code) and ``PermissionError``
    stays a ``PermissionError``, so session/CLI classification behaves
    exactly as with the in-process hub. Unknown names degrade to
    ``RuntimeError`` with the original name and message preserved.
    """
    name = payload.get("exc") or "RuntimeError"
    message = payload.get("message", "hub error")
    if name == "StrictChannelError":
        return StrictChannelError(payload.get("reason"), message)
    cls = _ERROR_CLASSES.get(name)
    if cls is None:
        return RuntimeError(f"{name}: {message}")
    return cls(message)


# -- client -------------------------------------------------------------------

class HubClient:
    """Duck-typed client stand-in for the in-process Hub (one connection).

    Implements the slice of the Hub API that ``proto.node.Node`` and
    ``tt_mcp.session.TransportSession`` use — ``join``, ``publish``,
    ``channels``, ``delivered``, ``rejected`` — over the loopback JSONL
    transport, so the node and session code paths are UNCHANGED. A daemon
    reader thread demultiplexes responses (matched by request id) and
    unsolicited ``deliver`` pushes into a real ``queue.Queue`` inbox, which
    is what ``Node.recv`` pulls from.

    Lifecycle: build via ``connect`` (hello handshake included); the inbox
    appears at ``join``; ``close`` ends the connection. Single-threaded
    clients (CLI, MCP server) are the design case; joins are not safe to
    run concurrently on one connection.
    """

    def __init__(self, sock, addr):
        """Wrap a connected socket and start the reader thread."""
        self._sock = sock
        self.addr = addr
        self._file = sock.makefile("rb")
        self._write_lock = threading.Lock()
        self._pend_lock = threading.Lock()
        self._inbox_lock = threading.Lock()
        self._pending = {}          # request id -> queue.Queue for response
        self._pre_inbox = []        # delivers that raced the join response
        self._next_id = 0
        self._closed = False
        self.inbox = None           # queue.Queue fed by deliver pushes
        self.delivered = 0          # local mirror of publish deliveries
        self.rejected = []          # local mirror of (sender, ch, reason)
        self.hello = None
        self._reader = threading.Thread(target=self._read_loop, daemon=True,
                                        name=f"ottp-reader-{addr}")
        self._reader.start()

    @classmethod
    def connect(cls, host: str, port: int, timeout: float = 10.0):
        """Connect to a hub process and complete the hello handshake.

        Raises ``TransportError`` on connect failure, timeout, or protocol
        mismatch.
        """
        try:
            sock = socket.create_connection((host, port), timeout=timeout)
        except OSError as e:
            raise TransportError(
                f"cannot connect to hub at {host}:{port}: {e}") from e
        # The connect timeout applies to the CONNECTION ATTEMPT only. Clear
        # it BEFORE the reader thread starts (it blocks in recv immediately,
        # and an in-progress recv keeps the timeout it started with): a
        # timeout-mode socket would kill the reader with socket.timeout after
        # 10 idle seconds, and a session idle longer than that would report
        # "connection closed" while the hub is perfectly healthy (finding
        # F-257-2, issue #69). The hello handshake stays bounded by call()'s
        # queue timeout; per-call response waits are bounded the same way.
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
                f"hub protocol mismatch: server {hello.get('protocol')!r} "
                f"!= client {PROTOCOL!r}")
        client.hello = hello
        log_event("transport.connect", addr=client.addr)
        return client

    # -- plumbing ---------------------------------------------------------
    def _send_line(self, obj: dict) -> None:
        """Write one JSON object as one newline-terminated line (locked)."""
        data = (json.dumps(obj, separators=(",", ":")) + _NL).encode("utf-8")
        with self._write_lock:
            self._sock.sendall(data)

    def call(self, method: str, params: dict | None = None,
             timeout: float = CALL_TIMEOUT) -> dict:
        """Send one request and return its result; raise on hub-side error.

        Hub policy failures are re-raised as the hub's own exception types
        (see ``_rebuild_error``); transport-level failures raise
        ``TransportError``.
        """
        if self._closed:
            raise TransportError(f"connection to hub {self.addr} is closed")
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
                    f"from hub {self.addr}") from None
        except OSError as e:
            raise TransportError(
                f"connection error during {method!r} on {self.addr}: {e}"
            ) from e
        finally:
            with self._pend_lock:
                self._pending.pop(rid, None)
        if not msg.get("ok"):
            raise _rebuild_error(msg)
        return msg.get("result") or {}

    def _read_loop(self) -> None:
        """Reader thread: dispatch responses to waiters, delivers to inbox."""
        try:
            for raw in self._file:
                line = raw.strip()
                if not line:
                    continue
                try:
                    msg = json.loads(line.decode("utf-8"))
                except (ValueError, UnicodeDecodeError):
                    log_event("transport.bad_line", addr=self.addr,
                              level="WARNING")
                    continue
                if "deliver" in msg:
                    self._route_deliver(msg["deliver"])
                    continue
                with self._pend_lock:
                    wait_q = self._pending.get(msg.get("id"))
                if wait_q is not None:
                    wait_q.put(msg)
        except (OSError, ValueError):
            pass
        finally:
            self._closed = True
            log_event("transport.reader_end", addr=self.addr)

    def _route_deliver(self, wire_hex) -> None:
        """Put one pushed frame into the inbox (buffered until join sets it).

        Deliver lines can race the join response; frames that arrive before
        ``join`` returned are buffered in ``_pre_inbox`` and flushed into
        the new queue there, so nothing is ever dropped.
        """
        try:
            frame = wire_hex_to_frame(wire_hex)
        except ValueError as e:
            log_event("transport.bad_frame", addr=self.addr, level="WARNING",
                      error=str(e))
            return
        with self._inbox_lock:
            if self.inbox is None:
                self._pre_inbox.append(frame)
            else:
                self.inbox.put(frame)

    # -- hub API slice ----------------------------------------------------
    def join(self, node_id: str, channel: int, public_key_hex: str,
             vocab_sha256: str | None = None,
             node_version: str | None = None,
             build_id: str | None = None):
        """Register with the hub process; return the live inbox queue.

        Mirrors ``Hub.join`` (including the §9.4 ``vocab_sha256`` argument
        and the banned-node ``PermissionError``); with a spool configured
        hub-side, everything spooled for this node drains into the returned
        queue over ``deliver`` pushes.

        Census fields (owner instruction 7784316117 §2): ``node_version``
        and ``build_id`` ride in the join params and land in the hub-side
        active-node census. They are OPTIONAL — an old client omits them
        and the hub records ``"unknown"`` (item 12). ``PROTOCOL`` stays 1:
        a compatible field addition, not a protocol bump.
        """
        params = {"node_id": node_id,
                  "channel": int(channel),
                  "public_key_hex": public_key_hex,
                  "vocab_sha256": vocab_sha256}
        if node_version is not None:
            params["node_version"] = str(node_version)
        if build_id is not None:
            params["build_id"] = str(build_id)
        result = self.call("join", params)
        q = queue.Queue()
        with self._inbox_lock:
            self.inbox = q
            pre, self._pre_inbox = self._pre_inbox, []
        for frame in pre:
            q.put(frame)
        log_event("transport.joined", addr=self.addr,
                  node_id=result.get("node_id"),
                  channel=result.get("channel"))
        return q

    def publish(self, frame) -> int:
        """Send one decoded Frame to the hub process; return deliveries.

        The frame crosses the wire as its canonical hex encoding (bytes
        UNCHANGED — version + signature preserved). Hub policy rejections
        (ban list, strict-channel §8.2, §9.3 seq) are re-raised as the
        hub-side exception types and mirrored into ``rejected``.
        """
        try:
            result = self.call("publish",
                               {"frame_hex": frame_to_wire_hex(frame)})
        except PermissionError as e:
            self.rejected.append((frame.sender, frame.channel,
                                  getattr(e, "reason", "banned")))
            raise
        n = int(result.get("deliveries", 0))
        self.delivered += n
        return n

    def channels(self) -> dict:
        """Return the hub process's live subscription snapshot."""
        result = self.call("status")
        return {int(ch): subs for ch, subs
                in result.get("channels", {}).items()}

    def census(self) -> dict:
        """Return the hub process's active-node census ({channel: record}).

        Each record carries ``count`` and ``nodes`` — the reported
        ``version``/``build`` per live node (``"unknown"`` when the node
        reported neither; instruction 7784316117 §2). An older hub that
        does not know the ``census`` key yields an empty dict.
        """
        result = self.call("status")
        return {int(ch): rec for ch, rec
                in result.get("census", {}).items()}

    def set_channel_mode(self, channel: int, mode: str) -> None:
        """Set a channel mode in the hub process (strict|auth|legacy)."""
        self.call("mode", {"channel": int(channel), "mode": mode})

    def channel_mode(self, channel: int) -> str:
        """Return the hub process's mode for a channel (via status)."""
        result = self.call("status")
        return result.get("modes", {}).get(str(int(channel)), "legacy")

    def attest(self, channel: int, node_id: str):
        """Return the hub process's §9.4 record (key, vocab) or None."""
        result = self.call("attest", {"channel": int(channel),
                                      "node_id": node_id})
        return (tuple(result["attestation"])
                if result.get("attestation") else None)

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


# -- server -------------------------------------------------------------------

class _ServerConn:
    """One hub-process client connection: request loop + inbox pump.

    The request loop dispatches methods onto the wrapped ``Hub``; after a
    ``join`` the queue the hub returned becomes this connection's pump
    source — a pump thread forwards every queued frame to the client as a
    ``deliver`` line, which is how live routing AND spool drains reach the
    client. One join per connection is the supported shape (a re-join
    starts a fresh pump; the previous one stops). On close the hub drops
    this connection's subscription (F-316-1 cleanup; identity-guarded).
    """

    def __init__(self, hub: Hub, sock, peer: str):
        """Bind the connection to the hub; open the read file + lock."""
        self.hub = hub
        self.sock = sock
        self.peer = peer
        self._file = sock.makefile("rb")
        self._write_lock = threading.Lock()
        self._pump_stop = None
        # F-316-1: the subscription this connection created, so the
        # cleanup on close can identify it (identity-guarded).
        self._joined = None        # (node_id, channel, inbox queue) | None

    def _send(self, obj: dict) -> None:
        """Write one JSON object as one newline-terminated line (locked)."""
        data = (json.dumps(obj, separators=(",", ":")) + _NL).encode("utf-8")
        with self._write_lock:
            self.sock.sendall(data)

    def _error(self, rid, exc: BaseException) -> None:
        """Serialize one hub-side exception as an error response."""
        self._send({"id": rid, "ok": False,
                    "exc": type(exc).__name__, "message": str(exc),
                    "reason": getattr(exc, "reason", None)})

    def serve(self) -> None:
        """Read requests until the client disconnects; then close."""
        log_event("hub.conn_open", addr=self.peer)
        try:
            for raw in self._file:
                line = raw.strip()
                if not line:
                    continue
                try:
                    msg = json.loads(line.decode("utf-8"))
                    if not isinstance(msg, dict):
                        # A JSON non-object is a malformed request
                        # line too. Before this guard "[1,2]" parsed
                        # fine and then .get() raised AttributeError
                        # INSIDE the except clause, which escapes the
                        # request loop and kills the connection.
                        raise ValueError("request line is not a JSON object")
                    rid = msg.get("id")
                except (ValueError, UnicodeDecodeError, AttributeError):
                    # F-259-2: answer AND record. The response is
                    # unchanged; the WARNING event completes the
                    # hub-side rejection census (the client side
                    # already logs transport.bad_line for the mirror
                    # case). The line itself is NEVER logged: a bad
                    # line can carry secrets.
                    log_event("hub.bad_request_line", level="WARNING",
                              addr=self.peer)
                    self._send({"ok": False, "exc": "ValueError",
                                "message": "malformed JSON request line"})
                    continue
                try:
                    result = self._dispatch(msg)
                    self._send({"id": rid, "ok": True, "result": result})
                except Exception as exc:  # hub policy + arg errors -> client
                    self._error(rid, exc)
        except (OSError, ValueError):
            pass
        finally:
            self._stop_pump()
            if self._joined is not None:
                node_id, channel, q = self._joined
                if self.hub.leave(channel, node_id, q):
                    log_event("hub.subscription_removed", addr=self.peer,
                              node_id=node_id, channel=channel)
                self._joined = None
            try:
                self.sock.close()
            except OSError:
                pass
            log_event("hub.conn_close", addr=self.peer)

    def _dispatch(self, msg: dict):
        """Run one request method; return its result dict (may raise)."""
        method = msg.get("method")
        params = msg.get("params") or {}
        if method == "hello":
            return {"protocol": PROTOCOL, "pid": os.getpid(),
                    "spool": self.hub.spool is not None}
        if method == "join":
            return self._do_join(params)
        if method == "publish":
            return self._do_publish(params)
        if method == "mode":
            return self._do_mode(params)
        if method == "attest":
            return self._do_attest(params)
        if method == "status":
            return self._do_status()
        raise ValueError(f"unknown method {method!r}")

    def _do_join(self, params: dict) -> dict:
        """Register the node on the real Hub and start the deliver pump."""
        node_id = params["node_id"]
        channel = int(params["channel"])
        # Census fields are OPTIONAL (item 12): an old client sends
        # neither, and the hub records "unknown" for it.
        version = params.get("node_version")
        build = params.get("build_id")
        q = self.hub.join(node_id, channel, params["public_key_hex"],
                          params.get("vocab_sha256"),
                          node_version=version, build_id=build)
        self._joined = (node_id, channel, q)
        self._attach_pump(q)
        return {"node_id": node_id, "channel": channel}

    def _attach_pump(self, q) -> None:
        """Forward everything in the hub-side inbox queue to the client."""
        self._stop_pump()
        stop = threading.Event()
        self._pump_stop = stop
        threading.Thread(target=self._pump_loop, args=(q, stop), daemon=True,
                         name=f"ottp-pump-{self.peer}").start()

    def _stop_pump(self) -> None:
        """Signal a previous pump thread (if any) to stop."""
        if self._pump_stop is not None:
            self._pump_stop.set()

    def _pump_loop(self, q, stop) -> None:
        """Pump thread: hub queue -> deliver lines (until stopped/lost)."""
        while not stop.is_set():
            try:
                frame = q.get(timeout=0.25)
            except queue.Empty:
                continue
            try:
                self._send({"deliver": frame_to_wire_hex(frame)})
            except (OSError, ValueError):
                log_event("hub.conn_pump_lost", addr=self.peer,
                          level="WARNING")
                return

    def _do_publish(self, params: dict) -> dict:
        """Decode one wire-hex frame and publish it on the real Hub."""
        frame = wire_hex_to_frame(params["frame_hex"])
        return {"deliveries": self.hub.publish(frame)}

    def _do_mode(self, params: dict) -> dict:
        """Set a channel mode on the real Hub; return the normalized mode."""
        channel = int(params["channel"])
        self.hub.set_channel_mode(channel, params["mode"])
        return {"channel": channel, "mode": self.hub.channel_mode(channel)}

    def _do_attest(self, params: dict) -> dict:
        """Return the §9.4 attestation record for (channel, node_id)."""
        record = self.hub.attestation(int(params["channel"]),
                                      params["node_id"])
        return {"attestation": list(record) if record else None}

    def _do_status(self) -> dict:
        """Return the hub observability snapshot (census/channels/counters)."""
        return {
            "channels": {str(ch): list(subs)
                         for ch, subs in self.hub.channels().items()},
            # Active-node census (instruction items 8-10): per-channel
            # count + the reported version/build of every live node.
            "census": {str(ch): rec
                       for ch, rec in self.hub.census().items()},
            "delivered": self.hub.delivered,
            "rejected": [list(r) for r in self.hub.rejected],
            "modes": {str(ch): m
                      for ch, m in self.hub._channel_modes.items()},
            "spool": self.hub.spool is not None,
        }


class HubServer:
    """Threaded TCP server fronting a real ``Hub`` (the hub-process core).

    ``start`` binds and begins accepting (one daemon thread per connection);
    ``port`` reports the bound port (``--port 0`` -> OS-assigned);
    ``wait`` blocks until ``stop``. Every policy decision (routing, bans,
    strict channels, seq, attestation, spool) is the unmodified ``Hub`` —
    this class is only the carrier.
    """

    def __init__(self, hub: Hub):
        """Create a server around one hub instance (not yet listening)."""
        self.hub = hub
        self._sock = None
        self._stopped = threading.Event()
        self._thread = None

    @property
    def port(self) -> int:
        """Return the bound port (valid after start)."""
        return self._sock.getsockname()[1]

    def start(self, host: str = DEFAULT_HOST, port: int = 0) -> "HubServer":
        """Bind host:port, listen, and start accepting connections."""
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.bind((host, port))
        sock.listen(16)
        sock.settimeout(0.5)
        self._sock = sock
        self._thread = threading.Thread(target=self._accept_loop, daemon=True,
                                        name="ottp-hub-accept")
        self._thread.start()
        log_event("hub.server_started", host=host, port=port)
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
                             daemon=True, name=f"ottp-hub-conn-{addr}").start()

    def _serve(self, sock, addr: str) -> None:
        """Serve one connection to completion."""
        _ServerConn(self.hub, sock, addr).serve()

    def wait(self) -> None:
        """Block until ``stop`` is called (the process main loop)."""
        while not self._stopped.wait(0.5):
            pass

    def stop(self) -> None:
        """Stop accepting and close the listening socket (idempotent)."""
        if self._stopped.is_set():
            return
        self._stopped.set()
        if self._sock is not None:
            try:
                self._sock.close()
            except OSError:
                pass


# -- hub process entry point ----------------------------------------------------

def build_parser() -> argparse.ArgumentParser:
    """Build the hub-process argument parser."""
    ap = argparse.ArgumentParser(
        prog="python -m proto.transport",
        description=(
            "Run the OTTP hub as its own localhost process (issue #68, "
            "B3-(a) test infrastructure). CLI clients connect with "
            "ottp --hub HOST:PORT. Frame bytes, strict-channel security "
            "and the spool are unchanged; localhost-only, NOT a relay "
            "network."),
    )
    ap.add_argument("--host", default=DEFAULT_HOST, metavar="HOST",
                    help="bind address (default: 127.0.0.1 — localhost-only "
                         "test infrastructure)")
    ap.add_argument("--port", type=int, default=0, metavar="PORT",
                    help="TCP port to listen on (0 = OS-assigned; the "
                         "chosen port is printed in the ready line)")
    ap.add_argument("--spool-dir", default=None, metavar="PATH",
                    help="enable the file-backed spool (ROADMAP A1) in this "
                         "hub process — offline delivery + restart drain")
    return ap


def main(argv=None) -> int:
    """Hub-process entry point: bind, print the ready line, serve.

    Prints exactly one line ``hub listening on HOST:PORT`` once ready
    (scripts and tests parse it), then serves until interrupted. Exit code
    0 on clean shutdown.
    """
    args = build_parser().parse_args(argv)
    hub = Hub(spool_dir=args.spool_dir)
    server = HubServer(hub).start(args.host, args.port)
    print(f"{READY_PREFIX}{args.host}:{server.port}", flush=True)
    try:
        server.wait()
    except KeyboardInterrupt:
        pass
    finally:
        server.stop()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
