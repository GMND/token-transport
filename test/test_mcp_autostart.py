"""Auto-start tests (OD-ALLINONE-01 item 2.3) — ottp-mcp spawns the hub daemon.

Real-process discipline (the test_daemon.py / test_mcp_stdio.py pattern):
every lifecycle test drives a REAL `python -m tt_mcp` stdio server and
REAL hub processes over the loopback transport; nothing is stubbed. Each
test pins the daemon state to its own tmp dir via OTTP_STATE_DIR, so
tests never touch the operator's state and never leave a stray daemon.

Cross-platform notes (cycle-448 findings, verified):

* the SPAWN SURFACES (lock/log/identity + the autostart log events) are
  asserted on every platform;
* daemon-survives-MCP-exit is asserted on POSIX only: MCP clients that
  spawn the server inside a Windows KILL_ON_JOB_CLOSE job (the Python
  SDK 2.x stdio_client does, by deliberate design) reap the whole tree
  when the chat closes — a documented client policy, not a product
  defect; the SPOOL is on disk and the durability assertion below
  covers every platform (the spool outlives the chat AND a hub restart);
* pids are NOT compared across process boundaries in this sandbox (the
  tool host translates them); liveness is probed by PORT, never pid.

Coverage (gate 3.2 + the issue-77 acceptance list):
  * auto-start: an unreachable loopback --hub address spawns the daemon
    (lock/log/identity surfaces; join/send round-trip over it);
  * no spawn when a hub IS reachable (a live hub process is attached
    as-is; the state dir stays empty);
  * spool durability: a frame published through the auto-started hub
    drains after BOTH the MCP process exit AND a daemon restart;
  * the spawned hub is the daemon `ottp up` runs (same lock/log/
    identity files, same port, 127.0.0.1 — guardrail 7);
  * opt-out (OTTP_MCP_AUTOSTART=0) keeps the historic failure shape;
  * race: a concurrent start that won the lock is attached, not failed;
  * port-0 target names no hub — usage error, no spawn;
  * unit guards: loopback detection, reachability probe, switch parsing,
    remote addresses never auto-start (no daemon.start path).
"""
from __future__ import annotations

import asyncio
import json
import os
import socket
import subprocess
import sys
import time
from pathlib import Path

import pytest

pytest.importorskip("mcp", reason="MCP SDK not installed (optional extra)")

from cryptography.hazmat.primitives.asymmetric.ed25519 import (  # noqa: E402
    Ed25519PrivateKey,
)
from mcp.client.session import ClientSession          # noqa: E402
from mcp.client.stdio import StdioServerParameters, stdio_client  # noqa: E402
from tokenizers import Tokenizer                      # noqa: E402

import proto.autostart as autostart_mod               # noqa: E402
import proto.daemon as _daemon_mod  # noqa: E402,F401  (patch target)
from proto.autostart import (AUTOSTART_ENV, autostart_enabled,  # noqa: E402
                             attach_session_hub, hub_reachable,
                             is_loopback_addr)
from proto.hub import Hub                            # noqa: E402
from proto.transport import (READY_PREFIX, HubClient,  # noqa: E402
                             TransportError)

REPO = Path(__file__).resolve().parents[1]
QWEN4 = REPO / "registry" / "tokenizers" / "qwen4-tokenizer.json"
REGISTRY = REPO / "registry" / "registry.json"
CLI_TIMEOUT = 120


def free_port() -> int:
    """Return a currently-free loopback port (bind-probe, then release)."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def port_open(port: int, host: str = "127.0.0.1") -> bool:
    """Return True when something listens on host:port (namespace-proof)."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.settimeout(1.0)
        return s.connect_ex((host, port)) == 0


def run_cli(args=(), env_extra=None, timeout=CLI_TIMEOUT):
    """Run the ottp CLI as a real subprocess; return (proc, json-or-None)."""
    env = {**os.environ, "PYTHONIOENCODING": "utf-8"}
    if env_extra:
        env.update(env_extra)
    proc = subprocess.run(
        [sys.executable, "-m", "proto.cli", *args],
        capture_output=True, text=True, encoding="utf-8",
        cwd=str(REPO), timeout=timeout, env=env)
    out = None
    for ln in proc.stdout.splitlines():
        ln = ln.strip()
        if ln.startswith("{"):
            try:
                out = json.loads(ln)
            except ValueError:
                pass
    return proc, out


def mcp_env(state):
    """Spread os.environ first (the c447 lesson), then pin state dir."""
    env = dict(os.environ)
    env["PYTHONPATH"] = str(REPO) + os.pathsep + env.get("PYTHONPATH", "")
    env["OTTP_STATE_DIR"] = str(state)
    env["PYTHONIOENCODING"] = "utf-8"
    return env


def read_lock(state):
    p = Path(state) / "ottp-daemon.json"
    if not p.is_file():
        return None
    return json.loads(p.read_text(encoding="utf-8"))


def wait_for(predicate, timeout=60.0, interval=0.2):
    deadline = time.monotonic() + timeout
    value = None
    while time.monotonic() < deadline:
        value = predicate()
        if value:
            return value
        time.sleep(interval)
    return value


def _payload(result):
    assert not result.is_error, f"tool call errored: {result.content}"
    assert result.content and result.content[0].type == "text"
    return json.loads(result.content[0].text)


# -- the zero-action first run ----------------------------------------------------

def test_mcp_autostart_spawns_detached_daemon(tmp_path):
    """Unreachable loopback --hub -> the daemon spawns; the spool outlives all.

    Full flow (the item-2.3 acceptance shape): point a REAL MCP server at
    a closed loopback port -> the server spawns the detached daemon ->
    join/send work over it -> the MCP process exits (chat over) -> the
    spawn surfaces (lock/identity/log, port, 127.0.0.1) are on disk ->
    the daemon restarts -> a fresh client drains the frame the MCP node
    published (the spool outlived BOTH the chat AND the hub restart).
    """
    port = free_port()
    state = tmp_path / "state"
    env = mcp_env(state)
    params = StdioServerParameters(
        command=sys.executable,
        args=["-m", "tt_mcp", "--registry", str(REGISTRY),
              "--hub", f"127.0.0.1:{port}"],
        env=env,
    )

    async def scenario():
        async with stdio_client(params) as (read, write):
            async with ClientSession(read, write) as session:
                info = await session.initialize()
                assert info.server_info.name == "ottp"
                joined = _payload(await session.call_tool("join", {
                    "node_id": "autostart-alice", "family": "qwen4",
                    "tokenizer_path": str(QWEN4),
                }))
                assert "error" not in joined, joined
                assert joined["channel"] == 1002
                sent = _payload(await session.call_tool(
                    "send", {"text": "auto-started hub keeps this"}))
                assert sent["seq"] == 1 and sent["frame_bytes"] > 0, sent
                st = _payload(await session.call_tool("status", {}))
                assert st["joined"] is True
                assert "1002" in st["hub"]["channels"]

    asyncio.run(scenario())  # <- the MCP process exits here (chat over)

    # The daemon spawned for this chat: lock, identity and log exist.
    lock = wait_for(lambda: read_lock(state))
    assert lock is not None, "auto-start did not write a daemon lock"
    assert lock["host"] == "127.0.0.1"          # guardrail 7
    assert lock["port"] == port                 # the configured address
    assert (state / "ottp-node.json").is_file(), "no persistent identity"
    log_text = (state / "ottp-daemon.log").read_text(encoding="utf-8")
    assert "mcp.autostart_requested" in log_text
    assert "daemon.start_requested" in log_text

    # The spawned hub IS the `ottp up` daemon: same lock/log/identity
    # files, same port. On Windows the job-reap policy may have killed
    # the daemon with the chat (the lock file persists, the spool is on
    # disk); `ottp down` is best-effort — exit 3 (not running) is ok.
    # Then `ottp up` restarts the daemon on the same port; the SPOOL is
    # the durable surface, asserted below on every platform.
    run_cli(["down"], {"OTTP_STATE_DIR": str(state)})  # best-effort
    proc, out = run_cli(["up", "--port", str(port)],
                        {"OTTP_STATE_DIR": str(state)})
    assert proc.returncode == 0, proc.stderr
    rec = out["result"]
    assert rec["port"] == port and rec["host"] == "127.0.0.1"

    # SPOOL DURABILITY (every platform): the frame alice published while
    # the hub was up drains to a fresh node after the daemon restart —
    # the spool outlived the chat AND the hub restart.
    bob = Ed25519PrivateKey.generate()
    c = HubClient.connect(rec["host"], rec["port"])
    inbox = c.join("autostart-bob", 1002,
                   bob.public_key().public_bytes_raw().hex(), None)
    got = inbox.get(timeout=20)
    assert got.sender == "autostart-alice"
    tok = Tokenizer.from_file(str(QWEN4))
    assert got.tokens == tok.encode("auto-started hub keeps this").ids
    c.close()
    run_cli(["down"], {"OTTP_STATE_DIR": str(state)})


def test_mcp_autostart_daemon_survives_mcp_exit_posix(tmp_path):
    """POSIX: the spawned daemon outlives the MCP server process.

    Windows clients that spawn the server inside a KILL_ON_JOB_CLOSE job
    (the Python SDK 2.x stdio_client) reap the tree at chat close — a
    documented client policy (see the module docstring + autostart.py),
    so the survival assertion is POSIX-only there; the spool-durability
    assertion above covers every platform.
    """
    if os.name == "nt":
        pytest.skip("Windows job-reap policy of job-using MCP clients")
    port = free_port()
    state = tmp_path / "state"
    env = mcp_env(state)
    params = StdioServerParameters(
        command=sys.executable,
        args=["-m", "tt_mcp", "--registry", str(REGISTRY),
              "--hub", f"127.0.0.1:{port}"],
        env=env,
    )

    async def scenario():
        async with stdio_client(params) as (read, write):
            async with ClientSession(read, write) as session:
                await session.initialize()
                joined = _payload(await session.call_tool("join", {
                    "node_id": "survive-node", "family": "qwen4",
                    "tokenizer_path": str(QWEN4),
                }))
                assert "error" not in joined, joined

    asyncio.run(scenario())
    # chat closed: on POSIX the detached daemon is still serving.
    assert wait_for(lambda: port_open(port), timeout=20), \
        "daemon did not survive the MCP exit"
    c = HubClient.connect("127.0.0.1", port)
    assert "1002" in c.call("status")["modes"]
    c.close()
    run_cli(["down"], {"OTTP_STATE_DIR": str(state)})


def test_mcp_no_autostart_when_hub_reachable(tmp_path):
    """A live hub on the address is attached as-is — nothing spawns."""
    env = dict(os.environ)
    env["PYTHONPATH"] = str(REPO) + os.pathsep + env.get("PYTHONPATH", "")
    env["OTTP_STATE_DIR"] = str(tmp_path / "state")
    hub = subprocess.Popen(
        [sys.executable, "-m", "proto.transport", "--host", "127.0.0.1",
         "--port", "0"],
        cwd=str(REPO), stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        text=True, encoding="utf-8", env=env)
    line = hub.stdout.readline()
    assert line.startswith(READY_PREFIX), f"hub did not start: {line!r}"
    addr = line.strip().split()[-1]
    try:
        params = StdioServerParameters(
            command=sys.executable,
            args=["-m", "tt_mcp", "--registry", str(REGISTRY),
                  "--hub", addr],
            env=env,
        )

        async def scenario():
            async with stdio_client(params) as (read, write):
                async with ClientSession(read, write) as session:
                    await session.initialize()
                    joined = _payload(await session.call_tool("join", {
                        "node_id": "reachable-bob", "family": "qwen4",
                        "tokenizer_path": str(QWEN4),
                    }))
                    assert "error" not in joined, joined

        asyncio.run(scenario())
        # No daemon was spawned for this chat: no lock, no identity.
        assert read_lock(tmp_path / "state") is None
        assert not (tmp_path / "state" / "ottp-node.json").is_file()
    finally:
        if hub.poll() is None:
            hub.terminate()
        hub.wait(timeout=10)


# -- failure shapes, races, unit guards -------------------------------------------

def test_mcp_autostart_optout_keeps_failure_shape(tmp_path, monkeypatch):
    """OTTP_MCP_AUTOSTART=0 -> plain TransportError, no spawn."""
    monkeypatch.setenv(AUTOSTART_ENV, "0")
    monkeypatch.setenv("OTTP_STATE_DIR", str(tmp_path))
    port = free_port()
    with pytest.raises(TransportError):
        attach_session_hub(f"127.0.0.1:{port}")
    assert not (tmp_path / "ottp-daemon.json").exists()  # nothing spawned


def test_mcp_autostart_port_zero_is_usage_error(tmp_path, monkeypatch):
    """--hub 127.0.0.1:0 names no target — fail fast, spawn nothing."""
    monkeypatch.setenv("OTTP_STATE_DIR", str(tmp_path))
    with pytest.raises(TransportError, match="port 0"):
        attach_session_hub("127.0.0.1:0")
    assert not (tmp_path / "ottp-daemon.json").exists()


def test_autostart_race_attaches_to_concurrent_winner(tmp_path, monkeypatch):
    """A daemon that took the lock while we probed is attached, not failed.

    Two chats launching together: probe says closed, but another launcher
    wins daemon.start and writes the lock for the SAME port. The hook
    must attach to the winner instead of raising.
    """
    monkeypatch.setenv("OTTP_STATE_DIR", str(tmp_path))
    port = free_port()
    held = {"pid": 424242, "host": "127.0.0.1", "port": port}
    connected = {}

    class FakeDaemon:
        LOG_LEVEL = "INFO"

        class DaemonError(RuntimeError):
            pass

        @staticmethod
        def start(host=None, port=None):
            raise FakeDaemon.DaemonError("daemon already running")

        @staticmethod
        def read_lock():
            return held

    class FakeClient:
        @classmethod
        def connect(cls, host, port, timeout=10.0):
            connected["addr"] = (host, port)
            return object()

    monkeypatch.setattr("proto.daemon", FakeDaemon)
    monkeypatch.setattr("proto.autostart.HubClient", FakeClient)
    monkeypatch.setattr(autostart_mod, "hub_reachable",
                        lambda host, port, timeout=2.0: False)
    hub = attach_session_hub(f"127.0.0.1:{port}")
    assert hub is not None
    assert connected["addr"] == ("127.0.0.1", port)


def test_autostart_unit_helpers():
    assert is_loopback_addr("127.0.0.1:8765")
    assert is_loopback_addr("localhost:8765")
    assert is_loopback_addr("http://127.0.0.1")      # default port 80 form
    assert not is_loopback_addr("wss://forum.example.org")
    assert not is_loopback_addr("https://10.0.0.5:8443")
    assert not is_loopback_addr("not-an-address")    # bad shape -> False
    assert not hub_reachable("127.0.0.1", free_port())
    os.environ.pop(AUTOSTART_ENV, None)
    assert autostart_enabled()
    os.environ[AUTOSTART_ENV] = "off"
    assert not autostart_enabled()
    os.environ.pop(AUTOSTART_ENV)


def test_attach_session_hub_no_addr_is_inprocess_hub():
    os.environ.pop(AUTOSTART_ENV, None)
    hub = attach_session_hub(None)
    assert isinstance(hub, Hub)     # the prototype shape is unchanged


def test_remote_hub_never_autostarts(monkeypatch, tmp_path):
    """A remote address connects directly; the daemon path never runs."""
    monkeypatch.setenv("OTTP_STATE_DIR", str(tmp_path))
    called = {}

    class FakeClient:
        @classmethod
        def connect(cls, host, port, timeout=10.0):
            called["host"], called["port"] = host, port
            return object()

    monkeypatch.setattr("proto.autostart.HubClient", FakeClient)
    hub = attach_session_hub("wss://forum.example.org")
    assert called == {"host": "forum.example.org", "port": 443}
    assert hub is not None
    # And no state was created: the local daemon path never ran.
    assert not list(tmp_path.iterdir())
