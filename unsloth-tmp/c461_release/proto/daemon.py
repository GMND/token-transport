"""`ottp up` — the local hub daemon (OD-ALLINONE-01 item 2.2).

The all-in-one local node: one command gives the user's PC a fully
working OTTP hub — bound to 127.0.0.1, default port 8765, auto-increment
on port conflict, lock file, JSONL log to file, persistent node identity
auto-generated on first run, DETACHED from the launching shell (the
daemon outlives it). Companion `ottp status` / `ottp down` report and
stop the daemon (minimal scope).

State layout (owner state dir, same convention as the bundle —
`proto.bundled.user_state_dir`; override `OTTP_STATE_DIR`):

    <state>/ottp-daemon.json   the lock/status file: pid, host, port,
                               log, config, started_at, protocol
    <state>/ottp-daemon.log    the daemon's JSONL log (ttlog sink)
    <state>/ottp-node.json     the persistent node identity (node_id,
                               family, tokenizer) — generated on first
                               run, reused by every later `ottp up`

The daemon is a forum server (`proto.forum.ForumServer`) running under
`python -m proto.forum --config <state>/ottp-daemon.config.json` with
DETACHED creation flags on POSIX (`start_new_session` — the daemon
survives the launching shell and its terminal) and a job-object-free
spawn on Windows (CREATE_NEW_PROCESS_GROUP; a child dies with its
console unless the console is killed, so shell-exit detachment holds
while the host session lives).

Security posture (guardrail 7): the daemon binds 127.0.0.1 by default.
`--host` is an explicit, documented conscious choice — pass it only
with a firewall rule that matches. The strict registry gates, the spool
and the wire format are the forum's unchanged (item 5: the Worker can
be re-activated later without client changes).

Usage::

    ottp up                 # first run: create identity + config, spawn
    ottp up --port 9000     # explicit port (auto-increment on conflict;
                            #   0 = OS-assigned, no scan)
    ottp status             # JSON: running/pid/host/port/families/...
    ottp down               # terminate the daemon (spool survives)

Exit codes follow the CLI map: 0 ok · 1 usage · 2 registry · 3 protocol
(a daemon that is already up, a failed start, `status`/`down` with no
lock) · 4 timeout.
"""
from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

from . import ttlog
from .bundled import resolve_registry_path, user_state_dir
from .identity import IdentityError, load_or_create_identity, load_or_create_key
from .transport import DEFAULT_HOST

#: Default listen port for the local daemon (item 2.2).
DEFAULT_PORT = 8765

#: Ports the auto-increment scan may try (inclusive upper bound).
MAX_PORT = 65535

#: Seconds to wait for the daemon's ready line / a live lock.
READY_TIMEOUT = 60.0

#: Seconds to wait for the daemon process to exit after termination.
STOP_TIMEOUT = 15.0

#: Default identity family for the first-run node config (qwen4 = the
#: active test scope per ARCH-9; change with --family before first run).
DEFAULT_FAMILY = "qwen4"

#: Ready-line prefix the daemon process prints (proto.forum contract).
FORUM_READY = "forum listening on "

#: ttlog level the daemon log sink uses.
LOG_LEVEL = "INFO"


class DaemonError(RuntimeError):
    """Daemon operation failed (start failed, lock stale, identity bad).

    The CLI classifies it as exit code 3 (protocol) — a daemon failure
    is a session-level failure, not a usage or registry error.
    """


# -- state paths ---------------------------------------------------------------

def state_dir() -> Path:
    """Return the daemon state directory (created on first use).

    The per-user state dir from `proto.bundled.user_state_dir` —
    `%LOCALAPPDATA%/ottp` (Windows), `~/Library/Application Support/ottp`
    (macOS), `$XDG_STATE_HOME/ottp` or `~/.local/state/ottp` (POSIX);
    `OTTP_STATE_DIR` overrides it (tests, unusual layouts).
    """
    d = user_state_dir()
    d.mkdir(parents=True, exist_ok=True)
    return d


def lock_path() -> Path:
    """Return the lock/status file path."""
    return state_dir() / "ottp-daemon.json"


def log_file() -> Path:
    """Return the daemon log file path (the ttlog JSONL sink)."""
    return state_dir() / "ottp-daemon.log"


def config_path() -> Path:
    """Return the generated forum-config path used by the daemon."""
    return state_dir() / "ottp-daemon.config.json"


def identity_path() -> Path:
    """Return the persistent node-identity config path."""
    return state_dir() / "ottp-node.json"


# -- port scan ------------------------------------------------------------------

def _port_open(host: str, port: int) -> bool:
    """Return True when something already listens on host:port."""
    import socket
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.settimeout(0.5)
        return s.connect_ex((host, port)) == 0


def resolve_free_port(host: str = DEFAULT_HOST, start: int = DEFAULT_PORT,
                      attempts: int = 100) -> int:
    """Return the first free port at/after ``start`` (auto-increment).

    Item 2.2: when the default port is taken, the next one wins (and the
    next, and so on). Bind-probing is the check — a socket test is not
    good enough for a hub that will really bind. Raises DaemonError when
    every port in the window is busy.
    """
    import socket
    if start == 0:
        return 0  # OS-assigned: no scan, the forum binds an ephemeral port
    for port in range(start, min(start + attempts, MAX_PORT + 1)):
        if _port_open(host, port):
            continue
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            try:
                s.bind((host, port))
            except OSError:
                continue
            return port
    raise DaemonError(
        f"no free port in {start}..{min(start + attempts, MAX_PORT)} on {host}")


# -- identity (persistent node config, item 2.2 clause 4) ----------------------

def load_identity(path=None, family: str = DEFAULT_FAMILY) -> dict:
    """Return the persistent node identity; generate it on first run.

    Delegates to ``proto.identity.load_or_create_identity`` — the
    identity is the node config at ``<state>/ottp-node.json`` (schema:
    node_id / family / tokenizer); the tokenizer value is the bundled
    marker ``"<bundled:family>"`` on first run (item 2.1: the baseline
    ships inside the package, no clone, no download). Every later
    ``ottp up`` REUSES the file: the identity is persistent across
    restarts. ``DaemonError`` wraps an ``IdentityError`` so the CLI
    classifies identity problems as exit code 3.
    """
    try:
        return load_or_create_identity(
            identity_path() if path is None else path, family=family)
    except IdentityError as e:
        raise DaemonError(str(e)) from e


def daemon_key() -> str:
    """Return the daemon's registration key hex (persisted, 0600)."""
    try:
        return load_or_create_key(state_dir())
    except IdentityError as e:
        raise DaemonError(str(e)) from e


# -- lock file -------------------------------------------------------------------

def read_lock() -> dict | None:
    """Return the lock dict when a daemon holds it, else None.

    A lock whose pid is not alive is stale: the file is removed and
    None returned (the daemon crashed without cleanup — the next
    `ottp up` starts fresh).
    """
    p = lock_path()
    if not p.is_file():
        return None
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        data = None
    if isinstance(data, dict) and _pid_alive(data.get("pid")):
        return data
    try:
        p.unlink()
    except OSError:
        pass
    return None


def write_lock(rec: dict) -> None:
    """Atomically write the lock/status file."""
    p = lock_path()
    tmp = p.with_suffix(".tmp")
    tmp.write_text(json.dumps(rec, indent=1) + "\n", encoding="utf-8")
    os.replace(tmp, p)


def remove_lock() -> None:
    """Remove the lock file if present (idempotent)."""
    try:
        lock_path().unlink()
    except OSError:
        pass


def _pid_alive(pid) -> bool:
    """Return True when ``pid`` names a live process (best effort)."""
    try:
        pid = int(pid)
    except (TypeError, ValueError):
        return False
    if pid <= 0:
        return False
    if os.name == "nt":
        # OpenProcess with QUERY_LIMITED_INFORMATION: no rights needed.
        try:
            import ctypes
            PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
            STILL_ACTIVE = 259
            kernel32 = ctypes.windll.kernel32
            h = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION,
                                     False, pid)
            if not h:
                return False
            code = ctypes.c_ulong()
            ok = kernel32.GetExitCodeProcess(h, ctypes.byref(code))
            kernel32.CloseHandle(h)
            return bool(ok) and code.value == STILL_ACTIVE
        except Exception:
            return True  # cannot tell: assume alive (fail safe)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return True
    return True


def _kill_pid(pid) -> bool:
    """Terminate ``pid`` (best effort); True when it was signalled."""
    try:
        pid = int(pid)
    except (TypeError, ValueError):
        return False
    if not _pid_alive(pid):
        return False
    try:
        if os.name == "nt":
            import ctypes
            kernel32 = ctypes.windll.kernel32
            h = kernel32.OpenProcess(0x0001 | 0x1000, False, pid)  # TERM+QUERY
            if not h:
                return False
            kernel32.TerminateProcess(h, 0)
            kernel32.CloseHandle(h)
            return True
        os.kill(pid, signal.SIGTERM)
        return True
    except OSError:
        return False


# -- daemon lifecycle -------------------------------------------------------------

def spawn(host: str, port: int, cfg: dict) -> subprocess.Popen:
    """Spawn the forum daemon process, detached from this one.

    POSIX: ``start_new_session=True`` — the child survives the launching
    shell and its terminal (item 2.2 clause 5). Windows:
    ``CREATE_NEW_PROCESS_GROUP`` — no job-object tricks; the child dies
    only when its console does, so detachment holds while the host
    session lives. The child inherits this process's state-dir env.
    ``stdout`` is a PIPE the caller reads: the forum prints exactly one
    ready line ``forum listening on HOST:PORT`` once bound — the only
    start signal that survives pid-namespace translation (the child
    reports its OWN os.getpid() in the lock; ``Popen.pid`` is the
    launcher-namespace view and they need not agree — cycle-448).
    """
    creationflags = 0
    if os.name == "nt":
        creationflags = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
    env = dict(os.environ)
    env.setdefault("OTTP_STATE_DIR", str(state_dir()))
    env["PYTHONIOENCODING"] = "utf-8"
    proc = subprocess.Popen(
        [sys.executable, "-m", "proto.forum", "--config", str(cfg),
         "--host", host, "--port", str(port)],
        stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
        stdin=subprocess.DEVNULL,
        cwd=str(Path(__file__).resolve().parent.parent),
        creationflags=creationflags,
        start_new_session=(os.name != "nt"),
        env=env,
    )
    ttlog.log_event("daemon.spawned", pid=proc.pid, host=host, port=port)
    return proc


def start(host: str = DEFAULT_HOST, port: int | None = None,
          family: str = DEFAULT_FAMILY, wait: float = READY_TIMEOUT) -> dict:
    """Bring the daemon up; return the lock record.

    Sequence (item 2.2): load or generate the persistent identity ->
    build the forum config in the state dir (registry = bundled
    baseline; spool = state dir; strict by default; the daemon hook
    keys name the lock file, the node identity and the log) ->
    resolve a free port (auto-increment on conflict) -> point ttlog at
    the log file -> spawn the detached forum process -> wait for the
    lock record the child writes -> return the record.

    Raises DaemonError when a daemon is already running (the lock is
    live), the identity is corrupt, or the child fails to start.
    """
    state_dir().mkdir(parents=True, exist_ok=True)

    held = read_lock()
    if held is not None:
        raise DaemonError(
            f"daemon already running (pid {held.get('pid')} at "
            f"{held.get('host')}:{held.get('port')}) — use 'ottp down' first")

    ident = load_identity(family=family)
    node_id = ident["node_id"]
    key_hex = daemon_key()
    forum_cfg = {"host": host, "port": port if port else 0,
                 "registry": str(resolve_registry_path(None)),
                 "spool_dir": str(state_dir()),
                 "default_mode": "strict", "legacy_channels": [],
                 "strict_channels": [], "public": False,
                 "daemon_lock": str(lock_path()),
                 "daemon_node": str(identity_path()),
                 "daemon_log": str(log_file()),
                 "daemon_port": port if port else 0,
                 "daemon_key": key_hex}
    cp = config_path()
    cp.write_text(json.dumps(forum_cfg, indent=1) + "\n", encoding="utf-8")

    if port == 0:
        # 0 = OS-assigned: the forum binds an ephemeral port; no scan.
        chosen = 0
    else:
        # Auto-increment on conflict (item 2.2): the requested port when
        # free, the next free port otherwise. The CLI default (None)
        # means the default port 8765.
        chosen = resolve_free_port(host, port if port is not None
                                   else DEFAULT_PORT)

    logp = log_file()
    ttlog.configure(LOG_LEVEL, str(logp))
    ttlog.log_event("daemon.start_requested", host=host, port=chosen,
                    node_id=node_id, family=ident["family"])

    proc = spawn(host, chosen, cp)
    rec = _await_lock(proc, host, chosen, cp, logp, node_id, wait)
    return rec


def _read_ready_line(proc: subprocess.Popen, deadline: float):
    """Return the forum ready line the child prints once bound (or None).

    The ready line is the pid-namespace-proof start signal: it names the
    HOST:PORT the child actually bound, printed by the child itself.
    Read on a short-lived reader thread (``select`` does NOT accept
    pipe handles on Windows — WinError 10038), polled against the
    deadline so a wedged child cannot block the launcher forever. The
    daemon lives on, so a thread parked on the pipe read is harmless;
    it is a daemon thread and dies with the launcher. Returns the line
    text, or None when the child died / the deadline passed.
    """
    import threading
    buf = []
    done = threading.Event()

    def _reader():
        try:
            # readline() — NOT read(n): on this Windows build a buffered
            # pipe read(n) blocks until the buffer fills (cycle-448 probe),
            # while readline() returns per line. The ready line is exactly
            # one line; EOF returns b'' and ends the thread.
            while True:
                line = proc.stdout.readline()
                if not line:
                    break
                buf.append(line)
                if FORUM_READY.encode("utf-8") in b"".join(buf):
                    break
        except (OSError, ValueError):
            pass
        finally:
            done.set()

    t = threading.Thread(target=_reader, daemon=True)
    t.start()
    while time.monotonic() < deadline:
        text = b"".join(buf).decode("utf-8", errors="replace")
        if FORUM_READY in text:
            for ln in text.splitlines():
                if ln.startswith(FORUM_READY):
                    return ln.strip()
        if done.is_set() and proc.poll() is not None:
            return None
        time.sleep(0.1)
    return None


def _await_lock(proc: subprocess.Popen, host: str, port: int, cp: Path,
                logp: Path, node_id: str, wait: float) -> dict:
    """Wait for the child to bind and take the lock; verify the surfaces.

    Cycle-448 fix: the old check ``lock.pid == proc.pid`` compared the
    child's OWN reported pid (os.getpid() inside the child) against the
    launcher-namespace ``Popen.pid`` — the two disagree whenever the
    launcher runs in a translated pid namespace (container/VM), which
    hung every fixed-port start for the full timeout. The start signal
    is now the child's own ready line (``forum listening on HOST:PORT``)
    plus a LIVE lock: the lock record the child writes names the child's
    own pid, and ``_pid_alive`` is a best-effort probe that may be
    namespace-blind (it returns True when it cannot tell) — so the
    ready line is authoritative, and the lock pid is kept for status.
    """
    deadline = time.monotonic() + wait
    ready = _read_ready_line(proc, deadline)
    if ready is None:
        err = ""
        try:
            err = (logp.read_text(encoding="utf-8",
                                  errors="replace")[-2000:]
                   if logp.is_file() else "")
        except OSError:
            pass
        if proc.poll() is not None:
            raise DaemonError(
                f"daemon process exited (rc={proc.returncode}) before it "
                f"took the lock — see {logp}" + (f":\n{err}" if err else ""))
        _kill_pid(proc.pid)
        raise DaemonError(
            f"daemon did not come up within {wait:.0f}s — see {logp}")
    # Ready line parsed: HOST:PORT the child bound (namespace-proof).
    _, _, addr = ready.rpartition(" ")
    rhost, _, rport_s = addr.rpartition(":")
    try:
        rport = int(rport_s)
    except ValueError:
        rport = port
    # The lock record must exist and name a reachable listener; its pid
    # is the child's own (kept for status/down, not compared to Popen.pid).
    rec = None
    grace = time.monotonic() + 5.0
    while time.monotonic() < grace:
        rec = read_lock()
        if rec is not None:
            break
        time.sleep(0.1)
    if rec is None:
        _kill_pid(proc.pid)
        raise DaemonError(
            f"daemon bound {addr} but never wrote its lock — see {logp}")
    ttlog.log_event("daemon.started", pid=rec.get("pid"), host=host,
                    port=rport, node_id=node_id,
                    config=str(cp), log=str(logp), ready=ready)
    return rec


def status() -> dict:
    """Return the daemon status (JSON-serialisable); ``running`` false = down.

    ``ottp status`` prints exactly this. A live lock carries pid, host,
    port, log, config, started_at and protocol; ``running`` is false
    when no live lock exists.
    """
    rec = read_lock()
    if rec is None:
        return {"running": False, "state_dir": str(state_dir()),
                "lock": str(lock_path()), "log": str(log_file())}
    out = {"running": True, "state_dir": str(state_dir()),
           "lock": str(lock_path()), "log": str(log_file())}
    out.update(rec)
    return out


def stop(wait: float = STOP_TIMEOUT) -> dict:
    """Stop the daemon (minimal scope: terminate + confirm); spool survives.

    Sends the termination the platform offers, waits for the process to
    exit, removes the lock, and returns the final status. Raises
    DaemonError when no live daemon exists.
    """
    rec = read_lock()
    if rec is None:
        raise DaemonError("daemon is not running (no live lock)")
    pid = rec.get("pid")
    _kill_pid(pid)
    deadline = time.monotonic() + wait
    while time.monotonic() < deadline and _pid_alive(pid):
        time.sleep(0.2)
    alive = _pid_alive(pid)
    remove_lock()
    ttlog.log_event("daemon.stopped", pid=pid, forced=alive)
    out = status()
    out["stopped_pid"] = pid
    out["forced"] = alive
    return out
