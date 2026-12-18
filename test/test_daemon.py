"""Daemon tests (OD-ALLINONE-01 item 2.2) — the `ottp up` local hub daemon.

Real-process discipline (the test_forum.py pattern): every lifecycle
test drives REAL subprocesses — the CLI (`python -m proto.cli up /
status / down`) and the daemon's own forum process — over the real
loopback transport. Nothing is stubbed. Each test redirects the daemon
state to its own tmp dir via OTTP_STATE_DIR, so tests never touch the
operator's state and never leave a stray daemon behind.

Coverage (gate 3.2 + the issue-76 acceptance list):
  * daemon lifecycle: up -> reachable -> down (lock, log, process)
  * port auto-increment on conflict (8765 busy -> 8766)
  * lock file: live lock contents; stale-lock recovery
  * log file: JSONL records land in the state dir
  * identity persistence: node_id stable across restarts; the census
    lists the identity node with a version
  * detachment: the daemon survives the parent (subprocess) that
    spawned `ottp up`
  * spool durability across a hub restart (real signed frame drain)
  * CLI output contract: one JSON object per command; exit codes
  * the forum-side daemon hook keys are accepted; the plain forum path
    is unchanged (no lock keys -> no daemon behavior)
"""
from __future__ import annotations

import json
import os
import socket
import subprocess
import sys
import time
from pathlib import Path

import pytest

from proto.framing import (decode_frame, encode_frame_v2,
                           frame_v2_prefix)
from proto.transport import HubClient

REPO = Path(__file__).resolve().parents[1]
CLI_TIMEOUT = 120


def run_cli(args=(), env_extra=None, timeout=CLI_TIMEOUT):
    """Run the CLI as a real subprocess; return (proc, parsed-json-or-None)."""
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


def daemon_env(state):
    """Pin the daemon state dir for one test.

    Spreads os.environ first: a MINIMAL env drops SYSTEMROOT and the
    other Windows system variables, and the child then fails with crypto
    (OpenSSL DRBG "entropy source strength too weak") and Winsock
    (WSAEPROVIDERFAILEDINIT) errors — an environment artifact, not a
    product defect. The product's own spawn path inherits the full env.
    """
    return {**os.environ, "OTTP_STATE_DIR": str(state),
            "PYTHONIOENCODING": "utf-8"}


def read_lock(state):
    """Read the daemon lock file (None when absent)."""
    p = Path(state) / "ottp-daemon.json"
    if not p.is_file():
        return None
    return json.loads(p.read_text(encoding="utf-8"))


def wait_for(predicate, timeout=30.0, interval=0.2):
    """Poll ``predicate`` until truthy or timeout; return its final value."""
    deadline = time.monotonic() + timeout
    value = None
    while time.monotonic() < deadline:
        value = predicate()
        if value:
            return value
        time.sleep(interval)
    return value


def pid_alive(pid) -> bool:
    """Return True when the pid names a live process (best effort).

    POSIX: ``os.kill(pid, 0)``. Windows: OpenProcess + exit code.
    """
    try:
        pid = int(pid)
    except (TypeError, ValueError):
        return False
    if os.name == "nt":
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


# -- the happy path: up -> status -> down ---------------------------------------

def test_daemon_lifecycle_up_status_down(tmp_path):
    """`ottp up` -> reachable (lock + census) -> `ottp down` -> gone."""
    env = daemon_env(tmp_path)
    proc, out = run_cli(["up", "--port", "0"], env)
    assert proc.returncode == 0, proc.stderr
    assert out and out["ok"] is True
    rec = out["result"]
    assert rec["host"] == "127.0.0.1"          # guardrail 7: loopback default
    assert rec["port"] > 0
    assert Path(rec["lock"]).is_file()
    assert Path(rec["log"]).is_file()
    lock = read_lock(tmp_path)
    assert lock and lock["pid"] == rec["pid"] and lock["port"] == rec["port"]

    # status reports the running daemon
    proc, out = run_cli(["status"], env)
    assert proc.returncode == 0 and out["ok"] is True
    st = out["result"]
    assert st["running"] is True
    assert st["pid"] == rec["pid"]

    # the daemon is really reachable: connect + strict channels present
    c = HubClient.connect(rec["host"], rec["port"])
    snap = c.call("status")
    assert "1002" in snap["modes"]             # registry channels strict
    c.close()

    # down stops it; status then reports not running
    proc, out = run_cli(["down"], env)
    assert proc.returncode == 0 and out["ok"] is True
    assert out["result"]["stopped_pid"] == rec["pid"]
    assert wait_for(lambda: not pid_alive(rec["pid"]), timeout=15)
    proc, out = run_cli(["status"], env)
    assert out["ok"] is True and out["result"]["running"] is False


def test_daemon_up_twice_is_protocol(tmp_path):
    """A second `ottp up` while the daemon runs exits 3 (protocol)."""
    env = daemon_env(tmp_path)
    proc, out = run_cli(["up", "--port", "0"], env)
    assert proc.returncode == 0 and out["ok"]
    try:
        proc, out = run_cli(["up", "--port", "0"], env)
        assert proc.returncode == 3
        assert out["ok"] is False
        assert "already running" in out["error"]
    finally:
        run_cli(["down"], env)


def test_daemon_down_without_daemon_is_protocol(tmp_path):
    """`ottp down` with no live daemon exits 3 (protocol)."""
    env = daemon_env(tmp_path)
    proc, out = run_cli(["down"], env)
    assert proc.returncode == 3
    assert out["ok"] is False


def test_daemon_status_without_daemon_ok(tmp_path):
    """`ottp status` with no daemon is ok + running=false (not an error)."""
    env = daemon_env(tmp_path)
    proc, out = run_cli(["status"], env)
    assert proc.returncode == 0 and out["ok"] is True
    assert out["result"]["running"] is False


# -- port handling ----------------------------------------------------------------

def _occupy_port():
    """Bind 127.0.0.1:8765 (or any free port) and return the socket."""
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    s.bind(("127.0.0.1", 0))
    s.listen(1)
    return s


def test_daemon_port_conflict_auto_increments(tmp_path):
    """A busy port -> the daemon auto-increments to the next free one.

    Item 2.2: "default port 8765, auto-increment on port conflict" —
    the rule applies to any requested port, not only the default. The
    test occupies a free port, asks the daemon for it, and asserts the
    daemon lands on the next one.
    """
    blocker = _occupy_port()
    busy = blocker.getsockname()[1]
    env = daemon_env(tmp_path)
    try:
        proc, out = run_cli(["up", "--port", str(busy)], env)
        assert proc.returncode == 0, proc.stderr
        rec = out["result"]
        assert rec["port"] == busy + 1, (
            f"expected auto-increment {busy} -> {busy + 1}, got {rec}")
        assert rec["host"] == "127.0.0.1"
    finally:
        run_cli(["down"], env)
        blocker.close()


def test_daemon_default_port_scan_when_8765_free(tmp_path):
    """The default-port path starts on 8765 when it is free.

    The test does NOT occupy 8765 (that would make the daemon
    auto-increment, which the conflict test covers); it only skips when
    8765 is already busy on this host.
    """
    probe = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    probe.settimeout(0.3)
    if probe.connect_ex(("127.0.0.1", 8765)) == 0:
        probe.close()
        pytest.skip("8765 already in use on this host")
    probe.close()
    env = daemon_env(tmp_path)
    proc, out = run_cli(["up"], env)
    assert proc.returncode == 0, proc.stderr
    rec = out["result"]
    assert rec["port"] == 8765
    run_cli(["down"], env)


# -- lock + log + identity ---------------------------------------------------------

def test_daemon_stale_lock_is_recovered(tmp_path):
    """A lock whose pid is dead is stale: the next `ottp up` wins."""
    env = daemon_env(tmp_path)
    # find a definitely-dead pid: spawn + wait
    dead = subprocess.Popen([sys.executable, "-c", "pass"])
    dead.wait()
    lock = {"pid": dead.pid, "host": "127.0.0.1", "port": 9999,
            "started_at": "2020-01-01T00:00:00+00:00", "protocol": 1,
            "lock": str(tmp_path / "ottp-daemon.json"),
            "log": str(tmp_path / "ottp-daemon.log")}
    (tmp_path / "ottp-daemon.json").write_text(json.dumps(lock),
                                               encoding="utf-8")
    proc, out = run_cli(["up", "--port", "0"], env)
    assert proc.returncode == 0, proc.stderr
    assert out["ok"] is True
    rec = out["result"]
    assert rec["pid"] != dead.pid
    assert read_lock(tmp_path)["pid"] == rec["pid"]
    run_cli(["down"], env)


def test_daemon_log_file_is_jsonl(tmp_path):
    """The daemon log is JSONL: one parseable record per line."""
    env = daemon_env(tmp_path)
    proc, out = run_cli(["up", "--port", "0"], env)
    assert proc.returncode == 0, proc.stderr
    try:
        logp = Path(out["result"]["log"])
        assert logp.is_file()
        # The identity join lands AFTER the lock (the launcher returns
        # once the lock exists); poll for the join event so the assertion
        # is not a race with the child's post-lock work.
        events = _wait_join_event(logp, timeout=15)
        lines = [ln for ln in logp.read_text(encoding="utf-8").splitlines()
                 if ln.strip()]
        assert lines, "the daemon log has no records"
        for ln in lines:
            rec = json.loads(ln)          # every line parses
            assert "ts" in rec and "event" in rec and "level" in rec
        assert "daemon.start_requested" in events
        assert "daemon.identity_joined" in events or \
            "daemon.identity_join_failed" in events
    finally:
        run_cli(["down"], env)


def _log_events(logp):
    """Return the event names in a daemon log file (None when unreadable)."""
    try:
        lines = [ln for ln in Path(logp).read_text(
            encoding="utf-8").splitlines() if ln.strip()]
    except OSError:
        return None
    return [json.loads(ln)["event"] for ln in lines]


def _wait_join_event(logp, timeout=15.0):
    """Poll the log until the identity join event lands; return events.

    Returns the event list once ``daemon.identity_joined`` OR
    ``daemon.identity_join_failed`` appears; on timeout returns the last
    observed list (the caller's assertion then fails with the real
    content — a missing join is a real defect, not a race).
    """
    deadline = time.monotonic() + timeout
    events = []
    while time.monotonic() < deadline:
        events = _log_events(logp) or []
        if ("daemon.identity_joined" in events
                or "daemon.identity_join_failed" in events):
            return events
        time.sleep(0.2)
    return events


def test_daemon_identity_persists_across_restarts(tmp_path):
    """The node identity survives restarts; the census lists it."""
    env = daemon_env(tmp_path)
    proc, out = run_cli(["up", "--port", "0"], env)
    assert proc.returncode == 0, proc.stderr
    rec1 = out["result"]
    ident1 = json.loads((tmp_path / "ottp-node.json").read_text(
        encoding="utf-8"))
    try:
        # the census lists the identity node with a reported version
        # (the join lands after the lock — poll for it)
        listed = _wait_census_node(rec1["host"], rec1["port"],
                                   ident1["node_id"], timeout=15)
        assert ident1["node_id"] in listed
        assert ident1["family"] == "qwen4"
        assert ident1["tokenizer"].startswith("<bundled:")

        run_cli(["down"], env)
        proc, out = run_cli(["up", "--port", "0"], env)
        rec2 = out["result"]
        ident2 = json.loads((tmp_path / "ottp-node.json").read_text(
            encoding="utf-8"))
        assert ident2 == ident1              # same identity, new process
        assert rec2["pid"] != rec1["pid"]
        # the census lists the identity again after the restart (the join
        # lands after the lock — poll for it)
        listed = _wait_census_node(rec2["host"], rec2["port"],
                                   ident1["node_id"], timeout=15)
        assert ident1["node_id"] in listed
        run_cli(["down"], env)
    finally:
        run_cli(["down"], env)


def _census_nodes(snap):
    """Return the node ids listed in a hub status snapshot's census."""
    return [n.get("node_id")
            for rec in snap.get("census", {}).values()
            for n in rec.get("nodes", [])]


def _wait_census_node(host, port, node_id, timeout=15.0):
    """Poll the hub until ``node_id`` appears in the census; return them.

    The daemon's identity join lands after the lock (the launcher returns
    once the lock exists), so the census needs a moment. On timeout the
    last observed list is returned (the caller's assertion then fails
    with the real content).
    """
    deadline = time.monotonic() + timeout
    listed = []
    while time.monotonic() < deadline:
        try:
            c = HubClient.connect(host, port)
            listed = _census_nodes(c.call("status"))
            c.close()
        except Exception:
            listed = []
        if node_id in listed:
            return listed
        time.sleep(0.2)
    return listed


def test_daemon_survives_parent_exit(tmp_path):
    """Detachment: the daemon outlives the parent that ran `ottp up`."""
    env = daemon_env(tmp_path)
    # The parent process runs `ottp up` as a CHILD and exits immediately;
    # the daemon must keep running after the parent is gone.
    NL = chr(10)
    parent_code = (
        "import subprocess, sys" + NL +
        "sys.exit(subprocess.run([sys.executable, '-m', 'proto.cli', 'up'," + NL +
        "                         '--port', '0'], cwd=%r).returncode)" + NL
    ) % (str(REPO),)
    proc = subprocess.Popen(
        [sys.executable, "-c", parent_code], env=env,
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        start_new_session=(os.name != "nt"))
    code = proc.wait(timeout=60)
    assert code == 0
    # the lock appeared; the daemon pid is alive and the port answers
    lock = wait_for(lambda: read_lock(tmp_path), timeout=30)
    assert lock, "no lock after the parent exited"
    assert pid_alive(lock["pid"])
    try:
        c = HubClient.connect(lock["host"], lock["port"])
        c.close()
    finally:
        run_cli(["down"], env)
    assert wait_for(lambda: not pid_alive(lock["pid"]), timeout=15)


# -- spool durability across a hub restart (real signed frame) -------------------

def test_daemon_spool_survives_restart(tmp_path):
    """A signed frame published while no one listens drains on rejoin."""
    from cryptography.hazmat.primitives.asymmetric.ed25519 import (
        Ed25519PrivateKey,
    )
    env = daemon_env(tmp_path)
    proc, out = run_cli(["up", "--port", "0"], env)
    assert proc.returncode == 0, proc.stderr
    rec = out["result"]
    try:
        alice = Ed25519PrivateKey.generate()
        c = HubClient.connect(rec["host"], rec["port"])
        c.join("daemon-alice", 1002,
               alice.public_key().public_bytes_raw().hex(), None,
               node_version="test")
        prefix = frame_v2_prefix(1002, "daemon-alice", 5, [14556, 494])
        frame = decode_frame(encode_frame_v2(
            1002, "daemon-alice", 5, [14556, 494],
            bytes.fromhex(alice.sign(prefix).hex())))
        # The daemon's own identity node is subscribed on 1002 (it joined
        # at startup), so the frame is delivered live to it AND spooled
        # (publish counts the live handoff). The spool is what survives
        # the restart — bob drains it below.
        assert c.publish(frame) >= 0
        c.close()

        run_cli(["down"], env)
        proc, out = run_cli(["up", "--port", "0"], env)
        rec = out["result"]

        c = HubClient.connect(rec["host"], rec["port"])
        inbox = c.join("daemon-bob", 1002, "00" * 32, None)
        got = inbox.get(timeout=10)
        assert got.sender == "daemon-alice"
        assert got.tokens == [14556, 494]
        assert got.seq == 5
        c.close()
    finally:
        run_cli(["down"], env)


# -- the forum-side hook: config keys accepted; plain path unchanged --------------

def test_forum_config_accepts_daemon_keys(tmp_path):
    """The daemon hook keys pass the forum schema; unknown keys still fail."""
    from proto.forum import load_forum_config
    cfg = {"host": "127.0.0.1", "port": 0, "public": False,
           "daemon_lock": str(tmp_path / "lock.json"),
           "daemon_node": str(tmp_path / "node.json"),
           "daemon_log": str(tmp_path / "log.jsonl"),
           "daemon_port": 8765,
           "daemon_key": "ab" * 32}
    p = tmp_path / "forum.json"
    p.write_text(json.dumps(cfg), encoding="utf-8")
    loaded = load_forum_config(p)
    assert loaded["daemon_lock"] == cfg["daemon_lock"]
    assert loaded["daemon_key"] == cfg["daemon_key"]
    cfg["nope"] = 1
    p.write_text(json.dumps(cfg), encoding="utf-8")
    with pytest.raises(Exception):
        load_forum_config(p)


def test_forum_plain_config_has_daemon_defaults(tmp_path):
    """A config without daemon keys gets the documented defaults."""
    from proto.forum import load_forum_config
    p = tmp_path / "forum.json"
    p.write_text(json.dumps({"host": "127.0.0.1", "port": 0}),
                 encoding="utf-8")
    loaded = load_forum_config(p)
    assert loaded["daemon_lock"] is None
    assert loaded["daemon_node"] is None
    assert loaded["daemon_port"] == 0
    assert loaded["daemon_key"] is None


# -- identity module (unit level) ---------------------------------------------------

def test_identity_load_or_create_roundtrip(tmp_path):
    """First run creates; second run reuses; a corrupt file raises."""
    from proto.identity import IdentityError, load_or_create_identity
    p = tmp_path / "node.json"
    ident = load_or_create_identity(p)
    assert ident["node_id"].startswith("node-")
    assert ident["family"] == "qwen4"
    assert ident["tokenizer"] == "<bundled:qwen4>"
    again = load_or_create_identity(p)
    assert again == ident
    p.write_text("{not json", encoding="utf-8")
    with pytest.raises(IdentityError):
        load_or_create_identity(p)


def test_identity_key_roundtrip(tmp_path):
    """The daemon key persists; the public half derives from it."""
    from proto.identity import key_public_hex, load_or_create_key
    k1 = load_or_create_key(tmp_path)
    assert len(k1) == 64
    k2 = load_or_create_key(tmp_path)
    assert k1 == k2
    pub = key_public_hex(k1)
    assert len(pub) == 64 and pub != k1
    from proto.hub import _verify_frame_signature
    from proto.framing import encode_frame_v2, frame_v2_prefix
    from cryptography.hazmat.primitives.asymmetric.ed25519 import (
        Ed25519PrivateKey,
    )
    priv = Ed25519PrivateKey.from_private_bytes(bytes.fromhex(k1))
    prefix = frame_v2_prefix(1002, "x", 1, [7])
    sig = priv.sign(prefix)
    frame = decode_frame(encode_frame_v2(1002, "x", 1, [7], sig))
    assert _verify_frame_signature(pub, frame)


def test_identity_tokenizer_marker_resolves(tmp_path):
    """The bundled marker materialises the shipped tokenizer file."""
    from proto.identity import identity_tokenizer
    tok = identity_tokenizer({"node_id": "n", "family": "qwen4",
                              "tokenizer": "<bundled:qwen4>"})
    assert Path(tok).is_file()
    assert Path(tok).name == "qwen4-tokenizer.json"
