"""Auto-start hook — `ottp-mcp` brings the hub daemon up (item 2.3).

Zero-action first run (OD-ALLINONE-01 item 2.3): when the MCP server is
pointed at a LOOPBACK hub address (``--hub 127.0.0.1:PORT`` /
``localhost:PORT``) and nothing is reachable there at server start, the
detached hub daemon (`proto.daemon.start` — the exact process `ottp up`
runs) is spawned instead of failing. The daemon is NOT a thread inside
the MCP server process: stdio MCP servers are ephemeral per chat, so the
spool must outlive chat sessions — a DETACHED child does.

Deliberate non-behaviours (documented, tested):

* no ``--hub`` -> the session keeps its in-process hub (prototype scope,
  spec gap G3) — nothing to reach, nothing to spawn;
* a remote hub address (``wss://``/``https://``, any non-loopback
  host) is never auto-started — a remote forum belongs to its operator
  (item 5.1: the Worker stays dormant, untouched);
* a loopback address that DOES answer -> attach to it, no spawn (an
  operator-managed hub on that port is respected).

Platform note (cycle-448, verified): the spawned daemon is DETACHED the
same way ``ottp up`` detaches it (POSIX ``start_new_session``; Windows
``CREATE_NEW_PROCESS_GROUP``) — it outlives the launching shell. On
POSIX it also outlives the MCP server process. MCP clients that spawn
the server inside a Windows job object with KILL_ON_JOB_CLOSE (the
Python SDK 2.x ``stdio_client`` does, by deliberate design) reap the
whole tree when the chat closes — the daemon dies WITH that client's
chat, but the SPOOL is on disk and survives: the next auto-start binds
a fresh daemon and the queued frames drain (zero loss). Clients that do
not job-reap (POSIX, manual spawns, non-job clients) keep the daemon
running across chats, as the directive intends.

Opt-out: ``OTTP_MCP_AUTOSTART=0`` (also ``false``/``no``/``off``) turns
the hook off for environments that must never see a spawned process.
The daemon binds 127.0.0.1 by default (guardrail 7) — auto-start only
ever spawns the local daemon, and the spawned lock record names the
configured port the daemon actually listens on.

Usage::

    from proto.autostart import attach_session_hub

    session = TransportSession(registry_path,
                               hub=attach_session_hub(args.hub))
"""
from __future__ import annotations

import os

from . import ttlog
from .transport import DEFAULT_HOST, HubClient, TransportError, parse_hub_addr

#: Env switch the auto-start hook honours (truthy values: unset/1/true/...).
AUTOSTART_ENV = "OTTP_MCP_AUTOSTART"

#: Falsy values for the switch (anything else leaves it ON).
OFF_VALUES = ("0", "false", "no", "off")

#: Loopback spellings accepted for the reachability probe.
LOOPBACK_HOSTS = ("127.0.0.1", "localhost")

#: Default reach-probe timeout (seconds) — short by design: the probe
#: only decides "spawn or attach", and a local refusal fails instantly.
PROBE_TIMEOUT = 2.0


class AutostartError(RuntimeError):
    """Auto-start could not bring a hub up (spawn/start failed)."""


def autostart_enabled() -> bool:
    """Return True unless ``OTTP_MCP_AUTOSTART`` names an off value."""
    val = os.environ.get(AUTOSTART_ENV)
    return val is None or val.strip().lower() not in OFF_VALUES


def is_loopback_addr(addr: str) -> bool:
    """Return True for ``127.0.0.1``/``localhost`` addresses, any URL form."""
    try:
        host, _port = parse_hub_addr(addr)
    except ValueError:
        return False
    return str(host).strip("[]").lower() in LOOPBACK_HOSTS


def hub_reachable(host: str, port: int, timeout: float = PROBE_TIMEOUT) -> bool:
    """Return True when a hub ANSWERS on host:port (connect + hello).

    A refused/absent local listener fails instantly; a non-hub listener
    fails the handshake; either way the answer is False and the caller
    may auto-start. Deliberately narrow: the probe never raises.
    """
    try:
        client = HubClient.connect(host, port, timeout=timeout)
    except (TransportError, OSError, ValueError):
        return False
    try:
        client.close()
    except Exception:
        pass
    return True


def attach_session_hub(hub_addr: str | None):
    """Return the session hub for ``hub_addr``, auto-starting a daemon if needed.

    ``None`` -> a fresh in-process :class:`~proto.hub.Hub` (the default
    prototype shape — unchanged). A reachable hub -> connect to it. An
    UNREACHABLE loopback hub -> spawn the detached daemon
    (``proto.daemon.start``) and connect to the lock record it reports.
    A failed spawn raises :class:`AutostartError` (the caller turns it
    into its own structured error); when a CONCURRENT start won the
    lock (two chats launching together), the winner's daemon is attached
    instead of failing. A port-0 target is a usage error (``--port 0``
    means OS-assigned for ``ottp up``; as a TARGET it names nothing).
    Non-loopback addresses never auto-start; the opt-out env switch
    leaves a failed loopback connect to raise the plain
    :class:`~proto.transport.TransportError`.
    """
    if hub_addr is None:
        from .hub import Hub  # local import: keeps the module hub-agnostic
        return Hub()

    host, port = parse_hub_addr(hub_addr)
    if not is_loopback_addr(hub_addr):
        # Remote forum: the operator's deployment answers (or it does not)
        # — auto-start is for the LOCAL daemon only (guardrail 7, 5.1).
        return HubClient.connect(host, port)

    if port == 0:
        raise TransportError(
            f"hub address {hub_addr!r}: port 0 names no target — pass a "
            f"real port (ottp up --port 0 is the OS-assigned SPAWN side)")

    if hub_reachable(host, port):
        return HubClient.connect(host, port)

    if not autostart_enabled():
        # Opted out: keep the historic failure shape exactly.
        return HubClient.connect(host, port)

    try:
        from . import daemon
        # Point the sink at the daemon log BEFORE the first event, so the
        # autostart events land in the operator-visible log (the daemon
        # child re-points ttlog at the same file; append mode, no loss).
        ttlog.configure(daemon.LOG_LEVEL, str(daemon.log_file()))
        log_requested = True
    except Exception:
        log_requested = False
    if log_requested:
        ttlog.log_event("mcp.autostart_requested", addr=hub_addr,
                        host=host, port=port)
    try:
        from . import daemon
        # family stays the daemon default (qwen4 = active test scope,
        # ARCH-9); an EXISTING identity file is always reused as-is.
        rec = daemon.start(host=DEFAULT_HOST, port=port)
    except daemon.DaemonError as e:
        # Race: a concurrent launch may have taken the lock while we
        # probed. Attach to the winner's daemon when it serves the
        # requested port; otherwise fail with the structured error.
        held = daemon.read_lock()
        if held is not None and held.get("port") == port:
            ttlog.log_event("mcp.autostart_race_attached", addr=hub_addr,
                            pid=held.get("pid"), port=held.get("port"))
            return HubClient.connect(held["host"], held["port"])
        raise AutostartError(
            f"hub auto-start failed for {hub_addr}: {e}") from e
    ttlog.log_event("mcp.autostart_started", addr=hub_addr,
                    pid=rec.get("pid"), host=rec.get("host"),
                    port=rec.get("port"))
    return HubClient.connect(rec["host"], rec["port"])
