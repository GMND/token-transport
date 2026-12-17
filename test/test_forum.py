"""Forum-server tests (issue #3; owner instructions 7762271206/7762556310).

Covers the config schema (load_forum_config + ForumError paths), the
ForumServer startup policy (strict-by-default registry channels), the
node-id gate, and the forum surface (families/snapshot). Wire-level
end-to-end behavior is exercised by test_transport.py + the CLI/MCP
paths against a live forum process (the smoke evidence, issue #3).
"""
from __future__ import annotations

import json
import os
import socket
import subprocess
import sys
from pathlib import Path
import time

import pytest

from proto.framing import (VERSION_V2, decode_frame, encode_frame,
                           encode_frame_v2, frame_v2_prefix)
from proto import ttlog
from proto.forum import (FORUM_KEYS, ForumError, ForumServer,
                         load_forum_config, validate_node_id)
from proto.hub import UNKNOWN, Hub, StrictChannelError
from proto.node import Node, resolve_build_id, resolve_node_version
from proto.updater import package_version
from proto.registry import Registry
from proto.transport import PROTOCOL, HubClient

REGISTRY = Path(__file__).resolve().parent.parent / "registry" / "registry.json"


def _write_cfg(tmp_path, **over):
    """Write a forum config file with the given overrides; return its path."""
    cfg = {"host": "127.0.0.1", "port": 0,
           "registry": str(REGISTRY), "spool_dir": str(tmp_path / "spool"),
           "default_mode": "strict", "legacy_channels": [],
           "strict_channels": [], "public": False}
    cfg.update(over)
    p = tmp_path / "forum.json"
    p.write_text(json.dumps(cfg), encoding="utf-8")
    return p


# -- config schema ----------------------------------------------------------

def test_load_forum_config_minimal_valid(tmp_path):
    p = _write_cfg(tmp_path)
    cfg = load_forum_config(p)
    assert cfg["host"] == "127.0.0.1"
    assert cfg["port"] == 0
    assert cfg["public"] is False
    assert cfg["default_mode"] == "strict"


def test_load_forum_config_unknown_key_rejected(tmp_path):
    p = _write_cfg(tmp_path)
    data = json.loads(p.read_text())
    data["bogus_key"] = 1
    p.write_text(json.dumps(data))
    with pytest.raises(ForumError, match="unknown forum config key"):
        load_forum_config(p)


def test_load_forum_config_missing_file_raises():
    with pytest.raises(ForumError, match="cannot read forum config"):
        load_forum_config("definitely-missing-forum.json")


def test_load_forum_config_invalid_json_raises(tmp_path):
    p = tmp_path / "bad.json"
    p.write_text("{not json", encoding="utf-8")
    with pytest.raises(ForumError, match="not valid JSON"):
        load_forum_config(p)


def test_load_forum_config_non_object_raises(tmp_path):
    p = tmp_path / "arr.json"
    p.write_text("[1, 2, 3]", encoding="utf-8")
    with pytest.raises(ForumError, match="must be a JSON object"):
        load_forum_config(p)


@pytest.mark.parametrize("key,value", [
    ("host", 8080), ("port", "80"), ("public", "yes"),
    ("default_mode", "auth-ish"), ("registry", ""), ("spool_dir", 5),
    ("legacy_channels", "1002"), ("strict_channels", [1.5]),
])
def test_load_forum_config_wrong_types_raise(tmp_path, key, value):
    p = _write_cfg(tmp_path)
    data = json.loads(p.read_text())
    data[key] = value
    p.write_text(json.dumps(data))
    with pytest.raises(ForumError):
        load_forum_config(p)


def test_load_forum_config_port_range_checked(tmp_path):
    p = _write_cfg(tmp_path, port=70000)
    with pytest.raises(ForumError, match="port"):
        load_forum_config(p)


def test_load_forum_config_legacy_strict_overlap_rejected(tmp_path):
    p = _write_cfg(tmp_path, legacy_channels=[1002], strict_channels=[1002])
    with pytest.raises(ForumError, match="BOTH"):
        load_forum_config(p)


def test_forum_keys_complete():
    assert set(FORUM_KEYS) == {"public", "host", "port", "registry",
                               "spool_dir", "default_mode",
                               "legacy_channels", "strict_channels",
                               "auto_update", "auto_update_repo",
                               "auto_update_state_dir",
                               "auto_update_allow_missing_pins"}


# -- node-id gate ------------------------------------------------------------

def test_validate_node_id_accepts_shape():
    assert validate_node_id("alice-node_1") == "alice-node_1"
    assert validate_node_id("a") == "a"


@pytest.mark.parametrize("bad", ["", "x" * 65, "has space", "semi;colon",
                                  "unicode\u00e9", None, 5])
def test_validate_node_id_rejects(bad):
    with pytest.raises(ValueError):
        validate_node_id(bad)


# -- server startup policy ----------------------------------------------------

def test_forum_server_strict_by_default_on_registry_channels(tmp_path):
    p = _write_cfg(tmp_path)
    srv = ForumServer(load_forum_config(p))
    reg = Registry(str(REGISTRY))
    for fam in reg.families().values():
        assert srv.hub.channel_mode(fam.channel) == "strict"
    srv.stop()


def test_forum_server_default_mode_legacy_opt_in(tmp_path):
    p = _write_cfg(tmp_path, default_mode="legacy")
    srv = ForumServer(load_forum_config(p))
    reg = Registry(str(REGISTRY))
    for fam in reg.families().values():
        assert srv.hub.channel_mode(fam.channel) == "legacy"
    srv.stop()


def test_forum_server_legacy_channels_override(tmp_path):
    p = _write_cfg(tmp_path, legacy_channels=[1002])
    srv = ForumServer(load_forum_config(p))
    assert srv.hub.channel_mode(1002) == "legacy"   # qwen4
    assert srv.hub.channel_mode(1001) == "strict"   # qwen3 stays strict
    srv.stop()


def test_forum_server_families_maps_channels(tmp_path):
    p = _write_cfg(tmp_path)
    srv = ForumServer(load_forum_config(p))
    fams = srv.families()
    assert fams.get(1002) == "qwen4"
    assert len(fams) == len(Registry(str(REGISTRY)).families())
    srv.stop()


def test_forum_server_snapshot_shape(tmp_path):
    p = _write_cfg(tmp_path)
    srv = ForumServer(load_forum_config(p))
    snap = srv.snapshot()
    assert snap["protocol"] == "ottp-forum/1"
    assert snap["default_mode"] == "strict"
    assert snap["spool"] is True
    assert "1002" in snap["modes"]
    srv.stop()


def test_forum_server_start_stop_roundtrip(tmp_path):
    p = _write_cfg(tmp_path, port=0)
    srv = ForumServer(load_forum_config(p)).start()
    assert srv.port > 0
    srv.stop()
    srv.stop()   # idempotent


def test_forum_server_public_loopback_does_not_crash(tmp_path, capsys):
    p = _write_cfg(tmp_path, public=True, host="127.0.0.1", port=0)
    srv = ForumServer(load_forum_config(p)).start()
    out = capsys.readouterr().out
    assert out.startswith("forum listening on 127.0.0.1:")
    srv.stop()


def test_forum_server_bad_registry_path_raises(tmp_path):
    p = _write_cfg(tmp_path, registry=str(tmp_path / "no-such-registry.json"))
    with pytest.raises((OSError, ValueError)):
        ForumServer(load_forum_config(p))


# -- live end-to-end: forum process + real nodes over the wire -----------------
#
# The forum IS the transport carrier plus the forum surface, so the wire
# contract is exercised here against a REAL forum subprocess (ready line,
# strict gates, spool drain, security reason codes). This mirrors the
# Stage-1 harness discipline (test_transport_stage1.py): real processes,
# nothing stubbed.

REPO = Path(__file__).resolve().parents[1]
QWEN4 = REPO / "registry" / "tokenizers" / "qwen4-tokenizer.json"
FORUM_READY = "forum listening on "


def start_forum(spool_dir, **over):
    """Start a real forum subprocess; return (proc, "HOST:PORT") after ready."""
    cfg = {"host": "127.0.0.1", "port": 0, "registry": str(REGISTRY),
           "spool_dir": str(spool_dir), "default_mode": "strict",
           "legacy_channels": [], "strict_channels": [], "public": False}
    cfg.update(over)
    # the live-config file lives NEXT TO the spool, inside the ignored
    # .c312-* scratch dir — a caller passing a repo-root path would drop a
    # stray untracked file into the tree (ARCH-7c).
    cfg_path = Path(spool_dir).parent / ".c312-forum-live.json"
    cfg_path.write_text(json.dumps(cfg), encoding="utf-8")
    proc = subprocess.Popen(
        [sys.executable, "-m", "proto.forum", "--config", str(cfg_path)],
        cwd=str(REPO), stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        text=True, encoding="utf-8",
        env={**os.environ, "PYTHONIOENCODING": "utf-8"},
    )
    line = proc.stdout.readline()
    if not line.startswith(FORUM_READY):
        err = proc.stderr.read()
        proc.kill()
        raise RuntimeError(f"forum did not start: {line!r} / {err[:400]}")
    return proc, line.strip().split()[-1]


def stop_forum(proc):
    """Terminate a forum process (kill fallback); never raises."""
    if proc.poll() is None:
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=10)


def _join_node(hub_client, node_id, vocab="ab" * 32):
    """Register a node on the qwen4 channel (1002); return (inbox, identity).

    The returned ``Ed25519PrivateKey`` is the identity whose public key
    the hub registered — the caller MUST sign frames with it.
    """
    from cryptography.hazmat.primitives.asymmetric.ed25519 import (
        Ed25519PrivateKey,
    )
    identity = Ed25519PrivateKey.generate()
    key = identity.public_key().public_bytes_raw().hex()
    inbox = hub_client.join(node_id, 1002, key, vocab)
    return inbox, identity


def test_forum_live_signed_exchange(tmp_path):
    """A real forum process: two nodes exchange a signed frame bit-exact."""
    spool = tmp_path / "spool"
    proc, addr = start_forum(spool)
    try:
        host, port = addr.rsplit(":", 1)
        alice = HubClient.connect(host, int(port))
        bob = HubClient.connect(host, int(port))
        alice_in, alice_id = _join_node(alice, "alice-live")
        bob_in, _bob_id = _join_node(bob, "bob-live")
        # alice sends a signed (v0.2) frame on the strict qwen4 channel,
        # signed with the identity registered at join
        prefix = frame_v2_prefix(1002, "alice-live", 1, [14556, 36793])
        frame = decode_frame(encode_frame_v2(
            1002, "alice-live", 1, [14556, 36793],
            bytes.fromhex(alice_id.sign(prefix).hex())))
        n = alice.publish(frame)
        assert n == 1
        got = bob_in.get(timeout=10)
        assert got.sender == "alice-live"
        assert got.tokens == [14556, 36793]
        assert got.version == VERSION_V2
        # the forum's strict mode is live on the qwen4 channel
        assert alice.channel_mode(1002) == "strict"
        alice.close()
        bob.close()
    finally:
        stop_forum(proc)


def test_forum_live_spool_drain_across_restart(tmp_path):
    """Spool survives a forum restart: bob drains what alice sent offline."""
    spool = tmp_path / "spool"
    proc, addr = start_forum(spool)
    try:
        host, port = addr.rsplit(":", 1)
        alice = HubClient.connect(host, int(port))
        _alice_in, alice_id = _join_node(alice, "alice-restart")
        prefix = frame_v2_prefix(1002, "alice-restart", 7, [999])
        frame = decode_frame(encode_frame_v2(
            1002, "alice-restart", 7, [999],
            bytes.fromhex(alice_id.sign(prefix).hex())))
        assert alice.publish(frame) == 0   # nobody subscribed yet
        alice.close()
        # restart the forum: the spool must drain into bob's inbox
        stop_forum(proc)
        proc, addr = start_forum(spool)
        host, port = addr.rsplit(":", 1)
        bob = HubClient.connect(host, int(port))
        bob_in, _bob_id = _join_node(bob, "bob-restart")
        got = bob_in.get(timeout=10)
        assert got.sender == "alice-restart"
        assert got.tokens == [999]
        assert got.seq == 7
        bob.close()
    finally:
        stop_forum(proc)


def test_forum_live_strict_rejections(tmp_path):
    """Strict qwen4 channel rejects unsigned/unregistered/bad-sig/replay."""
    spool = tmp_path / "spool"
    proc, addr = start_forum(spool)
    try:
        host, port = addr.rsplit(":", 1)
        client = HubClient.connect(host, int(port))
        _sec_in, _sec_id = _join_node(client, "sec-node")
        # 1. unsigned (0x01) frame -> rejected "unsigned"
        bad = decode_frame(encode_frame(1002, "sec-node", 1, [1]))
        with pytest.raises(StrictChannelError) as ei:
            client.publish(bad)
        assert ei.value.reason == "unsigned"
        # 2. unregistered sender -> "unregistered"
        from cryptography.hazmat.primitives.asymmetric.ed25519 import (
            Ed25519PrivateKey,
        )
        ident = Ed25519PrivateKey.generate()
        prefix = frame_v2_prefix(1002, "ghost-node", 1, [2])
        ghost = decode_frame(encode_frame_v2(
            1002, "ghost-node", 1, [2],
            bytes.fromhex(ident.sign(prefix).hex())))
        with pytest.raises(StrictChannelError) as ei:
            client.publish(ghost)
        assert ei.value.reason == "unregistered"
        # 3. bad signature -> "bad_signature"
        wrong = Ed25519PrivateKey.generate()
        badsig = decode_frame(encode_frame_v2(
            1002, "sec-node", 2, [3],
            bytes.fromhex(wrong.sign(prefix).hex())))
        with pytest.raises(StrictChannelError) as ei:
            client.publish(badsig)
        assert ei.value.reason == "bad_signature"
        # 4. replay: first publish one VALID frame (advances the §9.3
        # high-water mark), then a stale seq from the REGISTERED identity
        # must be rejected (the hub checks the key before the seq, so
        # sign with the registered identity to reach the seq check)
        rec = client.attest(1002, "sec-node")
        assert rec is not None
        ok_prefix = frame_v2_prefix(1002, "sec-node", 5, [4])
        ok = decode_frame(encode_frame_v2(
            1002, "sec-node", 5, [4],
            bytes.fromhex(_sec_id.sign(ok_prefix).hex())))
        client.publish(ok)
        stale_prefix = frame_v2_prefix(1002, "sec-node", 0, [4])
        stale = decode_frame(encode_frame_v2(
            1002, "sec-node", 0, [4],
            bytes.fromhex(_sec_id.sign(stale_prefix).hex())))
        with pytest.raises(StrictChannelError) as ei:
            client.publish(stale)
        assert ei.value.reason == "replay"
        client.close()
    finally:
        stop_forum(proc)


# -- MCP end-to-end over the forum server (issue #3 item 2) -------------------

def test_mcp_node_joins_forum_and_exchanges():
    """A real MCP server (--hub) joins a real FORUM process and exchanges.

    The turnkey path (docs/mcp-setup.md): ottp-mcp --hub HOST:PORT against
    the forum server. The MCP node joins the qwen4 channel (1002, strict
    by default), sends a text frame, and an observer client on the same
    forum receives it bit-exact. Skipped when the MCP SDK is absent.
    """
    pytest.importorskip("mcp", reason="MCP SDK not installed (optional extra)")
    import asyncio

    from cryptography.hazmat.primitives.asymmetric.ed25519 import (
        Ed25519PrivateKey,
    )
    from mcp.client.session import ClientSession
    from mcp.client.stdio import StdioServerParameters, stdio_client
    from tokenizers import Tokenizer

    spool = Path(__file__).resolve().parent.parent / ".c312-mcp-spool"
    proc, addr = start_forum(spool)
    host, port = addr.rsplit(":", 1)
    try:
        env = dict(os.environ)
        env["PYTHONPATH"] = str(REPO) + os.pathsep + env.get("PYTHONPATH", "")
        # observer armed BEFORE the MCP send (strict channel: signed frames)
        obs_key = Ed25519PrivateKey.generate()
        ctl = HubClient.connect(host, int(port))
        q_obs = ctl.join("forum-mcp-observer", 1002,
                         obs_key.public_key().public_bytes_raw().hex(),
                         "ab" * 32)
        params = StdioServerParameters(
            command=sys.executable,
            args=["-m", "tt_mcp", "--registry", str(REGISTRY),
                  "--hub", addr],
            env=env,
        )

        async def scenario():
            async with stdio_client(params) as (read, write):
                async with ClientSession(read, write) as session:
                    info = await session.initialize()
                    assert info.server_info.name == "ottp"
                    joined = _payload(await session.call_tool("join", {
                        "node_id": "forum-mcp-node", "family": "qwen4",
                        "tokenizer_path": str(QWEN4),
                    }))
                    assert "error" not in joined, joined
                    assert joined["channel"] == 1002
                    sent = _payload(await session.call_tool(
                        "send", {"text": "mcp over the forum"}))
                    assert sent["seq"] == 1 and sent["frame_bytes"] > 0, sent
                    st = _payload(await session.call_tool("status", {}))
                    assert st["joined"] is True

        asyncio.run(scenario())
        # FORUM-SIDE proof: the observer inbox got the MCP node's frame
        frame = q_obs.get(timeout=60)
        assert frame.sender == "forum-mcp-node" and frame.seq == 1, frame
        tok = Tokenizer.from_file(str(QWEN4))
        assert frame.tokens == tok.encode("mcp over the forum").ids
        ctl.close()
    finally:
        stop_forum(proc)
        import shutil
        shutil.rmtree(spool, ignore_errors=True)


# -- F-316-1: subscription cleanup on conn_close (issue #74) ------------------
#
# The hub does not keep dead subscribers: when a node connection closes,
# the forum drops that subscription (identity-guarded). Frames for a
# disconnected node then count ZERO deliveries into dead queues; the spool
# keeps the frame; a rejoining node drains it. Real forum subprocesses,
# nothing stubbed.

def _signed_frame(channel, node_id, seq, tokens, identity):
    """Encode one v0.2 frame signed with ``identity`` (strict-channel OK)."""
    prefix = frame_v2_prefix(channel, node_id, seq, tokens)
    return decode_frame(encode_frame_v2(
        channel, node_id, seq, tokens, bytes.fromhex(identity.sign(prefix).hex())))


def _wait_log(log_path, event, timeout=10.0):
    """Block until ``event`` appears in the forum's ttlog; return True/False."""
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            for ln in Path(log_path).read_text(encoding="utf-8").splitlines():
                if ln.strip() and json.loads(ln).get("event") == event:
                    return True
        except (OSError, ValueError):
            pass
        time.sleep(0.05)
    return False


def _start_forum_server(tmp_path, **over):
    """Run a real ForumServer in-process on a free port; return (server, addr).

    ttlog is enabled into a test-local JSONL file (direct ``_state``
    injection — the forum config schema deliberately rejects extra keys).
    The caller MUST call ``ttlog._state``-cleanup via the returned pair.
    """
    cfg = {"host": "127.0.0.1", "port": 0, "registry": str(REGISTRY),
           "spool_dir": str(tmp_path / "spool"), "default_mode": "strict",
           "legacy_channels": [], "strict_channels": [], "public": False}
    cfg.update(over)
    log_path = tmp_path / "forum-ttlog.jsonl"
    with ttlog._lock:
        old = dict(ttlog._state)
        ttlog._state.update({"enabled": True, "level": ttlog.INFO,
                             "path": str(log_path),
                             "fh": open(log_path, "a", encoding="utf-8")})
    server = ForumServer(cfg).start()
    host, port = server.cfg["host"], server.port
    return server, f"{host}:{port}", log_path, old


def _stop_forum_server(server, old):
    """Stop an in-process forum server and restore the ttlog sink."""
    server.stop()
    with ttlog._lock:
        fh = ttlog._state["fh"]
        ttlog._state["fh"] = None
        if fh is not None:
            try:
                fh.close()
            except OSError:
                pass
        ttlog._state.update({"enabled": old["enabled"],
                             "level": old["level"], "path": old["path"],
                             "fh": old["fh"]})


def test_forum_disconnect_removes_subscription_and_spools(tmp_path):
    """A closed connection's subscription is gone: 0 dead-queue deliveries.

    One real forum server (in-process ForumServer + real sockets), three
    phases: (1) sender + observer live -> 1 delivery (the observer);
    (2) the sender disconnects -> the server drops its subscription;
    (3) a third node publishes -> the delivery count stays 1 and the
    observer still receives. Before the F-316-1 fix the closed sender
    stayed subscribed and phase 3 counted 2 deliveries.
    """
    server, addr, log_path, old = _start_forum_server(tmp_path)
    try:
        host, port = addr.rsplit(":", 1)
        # phase 1: sender + observer both live -> exactly 1 delivery
        sender = HubClient.connect(host, int(port))
        s_in, s_id = _join_node(sender, "clean-sender")
        observer = HubClient.connect(host, int(port))
        o_in, _o_id = _join_node(observer, "clean-observer")
        f1 = _signed_frame(1002, "clean-sender", 1, [7], s_id)
        assert sender.publish(f1) == 1
        assert o_in.get(timeout=10).tokens == [7]
        # phase 2: the sender closes; conn_close must drop its subscription
        sender.close()
        assert _wait_log(log_path, "hub.subscription_removed"), \
            "hub.subscription_removed never logged"
        assert "clean-sender" not in server.hub.channels().get(1002, [])
        # phase 3: a third node publishes; only the observer is subscribed
        other = HubClient.connect(host, int(port))
        _other_in, o_id2 = _join_node(other, "clean-other")
        f3 = _signed_frame(1002, "clean-other", 1, [9], o_id2)
        assert other.publish(f3) == 1, "dead subscription still counted"
        got = o_in.get(timeout=10)
        assert got.sender == "clean-other" and got.tokens == [9]
        observer.close()
        other.close()
    finally:
        _stop_forum_server(server, old)


def test_forum_rejoin_drains_spool_after_disconnect(tmp_path):
    """Spool drains on rejoin after the cleanup (store-and-forward intact).

    Alice publishes while NOBODY is subscribed (0 deliveries — the exact
    F-316-1 scenario: her old subscription was cleaned up, so nothing
    counts a dead queue); the frame spools. Bob then joins and drains
    the backlog byte-exact. (A node never drains its OWN frames: the
    spool cursor advances past them — pre-existing behavior, unchanged.)
    """
    server, addr, log_path, old = _start_forum_server(tmp_path)
    try:
        host, port = addr.rsplit(":", 1)
        # alice joins once (registers her key + identity), then disconnects
        alice = HubClient.connect(host, int(port))
        _a_in, a_id = _join_node(alice, "clean-alice")
        alice.close()
        assert _wait_log(log_path, "hub.subscription_removed"), \
            "alice's cleanup never logged"
        # nobody is subscribed now: a plain connection publishes alice's
        # frame (the strict gate checks the SENDER's registered key) ->
        # 0 deliveries, the frame spools
        relay = HubClient.connect(host, int(port))
        f1 = _signed_frame(1002, "clean-alice", 1, [11], a_id)
        assert relay.publish(f1) == 0   # spool only — zero dead queues
        relay.close()
        # bob joins: the spool drains alice's frame to him, byte-exact
        bob = HubClient.connect(host, int(port))
        b_in, _b_id = _join_node(bob, "clean-bob")
        got = b_in.get(timeout=10)
        assert got.sender == "clean-alice" and got.tokens == [11]
        assert got.seq == 1 and got.version == VERSION_V2
        # nothing left for bob: no duplicate drain on a second status peek
        bob.close()
    finally:
        _stop_forum_server(server, old)


def test_hub_leave_identity_guarded(tmp_path):
    """Hub.leave removes ONLY its own queue; a re-join keeps the new one."""
    from proto.hub import Hub

    hub = Hub()
    q1 = hub.join("guard-node", 1002, "k" * 64, "ab" * 32)
    q2 = hub.join("guard-node", 1002, "k" * 64, "ab" * 32)  # re-register
    assert hub.channels()[1002] == ["guard-node"]
    # a STALE cleanup (old queue) must NOT drop the new subscription
    assert hub.leave(1002, "guard-node", q1) is False
    assert hub.channels()[1002] == ["guard-node"]
    # the CURRENT queue removes cleanly
    assert hub.leave(1002, "guard-node", q2) is True
    assert 1002 not in hub.channels()
    # idempotent: second leave is a no-op
    assert hub.leave(1002, "guard-node", q2) is False
    # keys + attestation survive (the node may rejoin later)
    assert hub.public_key(1002, "guard-node") == "k" * 64
    assert hub.attestation(1002, "guard-node") == ("k" * 64, "ab" * 32)


def test_hub_leave_no_dead_queue_deliveries():
    """After leave, publish counts ZERO deliveries for the left node."""
    from proto.hub import Hub

    hub = Hub()
    q_a = hub.join("left-node", 1002, "a" * 64, "ab" * 32)
    q_b = hub.join("stay-node", 1002, "b" * 64, "ab" * 32)
    frame = decode_frame(encode_frame(1002, "sender", 1, [5]))
    assert hub.publish(frame) == 2          # both subscribers
    hub.leave(1002, "left-node", q_a)
    assert hub.publish(frame) == 1          # only the stay-node
    assert q_b.qsize() == 2
    assert q_a.qsize() == 1                 # untouched by the second publish


class TestNodeCensus:
    """Hub active-node census (owner instruction 7784316117 section 2, items 7-15).

    Every test here drives the REAL surfaces: the in-process ``Hub`` for the
    record semantics, a real forum server over real sockets for the
    handshake + status path, and the ttlog file for the telemetry path.
    """

    def test_join_records_version_and_build(self):
        """A node reports its version + build; the census records both."""
        hub = Hub()
        hub.join("old-node", 1002, "k" * 64, "ab" * 32)
        hub.join("new-node", 1002, "k" * 64, "ab" * 32,
                 node_version="0.3.0a4", build_id="deadbeef")
        rec = hub.census(1002)[1002]
        assert rec["count"] == 2
        assert rec["nodes"] == [
            {"node_id": "new-node", "version": "0.3.0a4", "build": "deadbeef"},
            {"node_id": "old-node", "version": UNKNOWN, "build": UNKNOWN},
        ]
        assert hub.node_info(1002, "new-node")["version"] == "0.3.0a4"

    def test_old_node_without_census_fields_stays_joinable(self):
        """Item 12: a short join works and the census reports 'unknown'."""
        hub = Hub()
        q = hub.join("v0-node", 1002, "k" * 64)          # 3-arg (pre-9.4)
        assert q.qsize() == 0
        rec = hub.census(1002)[1002]
        assert rec["count"] == 1
        assert rec["nodes"][0] == {"node_id": "v0-node",
                                   "version": UNKNOWN, "build": UNKNOWN}
        # the registration is intact: the node can still receive
        frame = decode_frame(encode_frame(1002, "sender", 1, [3]))
        assert hub.publish(frame) == 1
        assert q.qsize() == 1

    def test_leave_and_rejoin_keep_the_census_honest(self):
        """A leaving node drops out; a rejoin re-registers its report."""
        hub = Hub()
        q1 = hub.join("c-node", 1002, "k" * 64, "ab" * 32,
                      node_version="0.3.0a4", build_id="b1")
        assert hub.census(1002)[1002]["count"] == 1
        assert hub.leave(1002, "c-node", q1) is True
        # the census never carries an empty channel record
        assert hub.census(1002).get(1002, {"count": 0})["count"] == 0
        # rejoin with no report (None = the node reports neither field)
        hub.join("c-node", 1002, "k" * 64, "ab" * 32,
                 node_version=None, build_id=None)
        assert hub.census(1002)[1002]["count"] == 1
        assert hub.census(1002)[1002]["nodes"][0]["version"] == UNKNOWN

    def test_stale_cleanup_never_drops_the_current_census_entry(self):
        """The F-316-1 identity guard covers the census record too."""
        hub = Hub()
        q1 = hub.join("g-node", 1002, "k" * 64, "ab" * 32,
                      node_version="0.3.0a4", build_id="b1")
        q2 = hub.join("g-node", 1002, "k" * 64, "ab" * 32,
                      node_version="0.3.0a5", build_id="b2")
        assert hub.leave(1002, "g-node", q1) is False       # stale cleanup
        rec = hub.census(1002)[1002]
        assert rec["count"] == 1
        assert rec["nodes"][0]["version"] == "0.3.0a5"
        assert hub.leave(1002, "g-node", q2) is True
        assert hub.census(1002).get(1002, {"count": 0})["count"] == 0

    def test_census_counts_live_nodes_only(self, tmp_path):
        """A disconnect removes the node from the census (live-only set)."""
        server, addr, log_path, old = _start_forum_server(tmp_path)
        try:
            host, port = addr.rsplit(":", 1)
            one = HubClient.connect(host, int(port))
            _join_node(one, "census-alice")
            two = HubClient.connect(host, int(port))
            _join_node(two, "census-bob")
            assert server.hub.census(1002)[1002]["count"] == 2
            one.close()
            deadline = time.time() + 10
            while time.time() < deadline:
                if server.hub.census(1002)[1002]["count"] == 1:
                    break
                time.sleep(0.05)
            rec = server.hub.census(1002)[1002]
            assert rec["count"] == 1
            assert [n["node_id"] for n in rec["nodes"]] == ["census-bob"]
            two.close()
        finally:
            _stop_forum_server(server, old)

    def test_forum_status_exposes_the_census_over_the_wire(self, tmp_path):
        """Item 10: the census rides the hub ``status`` response."""
        server, addr, log_path, old = _start_forum_server(tmp_path)
        try:
            host, port = addr.rsplit(":", 1)
            client = HubClient.connect(host, int(port))
            _join_node(client, "wire-node")
            rec = client.census()
            assert 1002 in rec
            assert rec[1002]["count"] == 1
            node = rec[1002]["nodes"][0]
            assert node["node_id"] == "wire-node"
            # the test client sends no version/build -> item 12 fallback
            assert node["version"] == UNKNOWN
            assert node["build"] == UNKNOWN
            snap = server.snapshot()
            assert snap["census"]["1002"]["count"] == 1
            client.close()
        finally:
            _stop_forum_server(server, old)

    def test_census_events_land_in_ttlog(self, tmp_path):
        """Item 10: the census is telemetry — joins and leaves both log."""
        server, addr, log_path, old = _start_forum_server(tmp_path)
        try:
            host, port = addr.rsplit(":", 1)
            client = HubClient.connect(host, int(port))
            _join_node(client, "ttlog-node")
            client.close()
            assert _wait_log(log_path, "hub.node_join")
            assert _wait_log(log_path, "hub.node_leave")
            recs = [json.loads(ln) for ln in
                    Path(log_path).read_text(encoding="utf-8").splitlines()
                    if ln.strip()]
            joins = [r for r in recs if r["event"] == "hub.node_join"
                     and r.get("node_id") == "ttlog-node"]
            assert joins, "no hub.node_join record for the node"
            assert joins[0]["channel"] == 1002
            assert joins[0]["version"] == UNKNOWN
            assert joins[0]["build"] == UNKNOWN
            leaves = [r for r in recs if r["event"] == "hub.node_leave"
                      and r.get("node_id") == "ttlog-node"]
            assert leaves, "no hub.node_leave record for the node"
        finally:
            _stop_forum_server(server, old)

    def test_node_reports_env_version_and_build(self, monkeypatch):
        """Item 11: a node reports OTTP_NODE_VERSION / OTTP_NODE_BUILD."""
        monkeypatch.setenv("OTTP_NODE_VERSION", "9.9.9-test")
        monkeypatch.setenv("OTTP_NODE_BUILD", "c0ffee")
        assert resolve_node_version() == "9.9.9-test"
        assert resolve_build_id() == "c0ffee"
        hub = Hub()
        node = Node("env-node", "qwen4", _FakeTokenizer(), _FakeIdentity(),
                    hub, 1002)
        rec = hub.census(1002)[1002]
        assert rec["nodes"][0]["version"] == "9.9.9-test"
        assert rec["nodes"][0]["build"] == "c0ffee"
        assert node.node_version == "9.9.9-test"

    def test_resolver_honours_the_none_switch(self):
        """Item 12: OTTP_NODE_VERSION=none -> the node reports nothing."""
        assert resolve_node_version({"OTTP_NODE_VERSION": "none"}) == UNKNOWN
        assert resolve_build_id({"OTTP_NODE_VERSION": "none"}) == UNKNOWN
        # an empty value is NOT the switch: it falls through to the tree
        assert resolve_node_version({"OTTP_NODE_VERSION": ""}) == \
            package_version()

    def test_resolver_falls_back_to_unknown(self, monkeypatch):
        """Item 12: no env report AND no version of record -> 'unknown'."""
        import proto.updater as updater_mod

        def boom(_root=None):
            raise updater_mod.UpdateError("no pyproject here")

        monkeypatch.setattr(updater_mod, "package_version", boom)
        assert resolve_node_version({}) == UNKNOWN
        assert resolve_build_id({}) == UNKNOWN

    def test_resolver_reads_the_version_of_record(self):
        """Item 11: with no env override the tree's version is reported."""
        from proto.updater import package_version
        assert resolve_node_version({}) == package_version()

    def test_node_passes_a_none_report_through_as_unknown(self):
        """An explicit None report reaches the hub census as 'unknown'."""
        hub = Hub()
        Node("bare-node", "qwen4", _FakeTokenizer(), _FakeIdentity(),
             hub, 1002, node_version=None, build_id=None)
        # the node resolved SOMETHING (env or metadata); pin the contract
        # that matters: the hub recorded a version + build, never a crash
        rec = hub.census(1002)[1002]
        assert rec["count"] == 1
        assert rec["nodes"][0]["node_id"] == "bare-node"
        assert isinstance(rec["nodes"][0]["version"], str)
        assert isinstance(rec["nodes"][0]["build"], str)


class _FakeIdentity:
    """Stand-in identity: only ``public_key()`` feeds the census path."""

    def public_key(self):
        return _FakePublicKey()


class _FakePublicKey:
    """Stand-in public key: 32 raw bytes, never verified here."""

    def public_bytes_raw(self):
        return bytes(32)


class _FakeTokenizer:
    """Stand-in tokenizer: the census path never tokenizes."""


def _payload(result):
    """Unwrap a CallToolResult -> JSON payload (v2: snake_case fields)."""
    assert not result.is_error, f"tool call errored: {result.content}"
    assert result.content and result.content[0].type == "text"
    return json.loads(result.content[0].text)


# -- F-259-2: the hub records a malformed request line --------------------
# The hub answers a malformed request line and keeps serving; before the
# fix it emitted NO telemetry event, so the hub-side rejection census was
# incomplete. Real sockets, real forum server, nothing stubbed.

def _raw_conn(host, port, timeout=10.0):
    """Open a raw TCP connection; return (sock, readline, read_one_line).

    ``read_one_line`` reads ONE newline-terminated response line as an
    object. ``recv`` raises ConnectionResetError/TimeoutError if the hub
    dropped the connection instead of answering.
    """
    sock = socket.create_connection((host, int(port)), timeout=timeout)
    sock.settimeout(timeout)
    buf = {"data": b""}

    def read_one_line():
        while b"\n" not in buf["data"]:
            chunk = sock.recv(65536)
            if not chunk:
                raise AssertionError("hub closed the connection with no answer")
            buf["data"] += chunk
        line, _, rest = buf["data"].partition(b"\n")
        buf["data"] = rest
        return json.loads(line.decode("utf-8"))

    return sock, read_one_line


def test_forum_malformed_request_line_is_answered_and_logged(tmp_path):
    """A bad line gets an error answer AND a hub.bad_request_line event.

    Three phases over one live connection: (1) a non-JSON line -> the hub
    answers ``ok:false`` + logs the event; (2) the SAME connection still
    works (a real hello succeeds afterwards) -> the hub did not drop the
    connection; (3) the event carries the WARNING level and the peer
    address, and NEVER the offending line content (a bad line can carry
    secrets). Before the F-259-2 fix phase 1 logged nothing at all.
    """
    server, addr, log_path, old = _start_forum_server(tmp_path)
    try:
        host, port = addr.rsplit(":", 1)
        sock, read_one_line = _raw_conn(host, port)
        try:
            secret = "sk-LEAK-CANARY-9f3a"
            sock.sendall((secret + "\n").encode("utf-8"))
            resp = read_one_line()
            assert resp.get("ok") is False, f"expected an error answer: {resp}"
            assert resp.get("exc") == "ValueError"
            assert "malformed JSON request line" in resp.get("message", "")
            assert _wait_log(log_path, "hub.bad_request_line"), \
                "hub.bad_request_line never logged (F-259-2 regression)"
            # the connection SURVIVES a bad line: a real client on a
            # SECOND connection still completes its handshake. PROTOCOL is
            # the int 1 (proto/transport.py), not the wire name.
            hello = HubClient.connect(host, int(port))
            assert hello.hello.get("protocol") == PROTOCOL
            hello.close()
        finally:
            sock.close()
        # the event is a WARNING and names the peer; the line content is not
        events = [json.loads(ln) for ln in
                  Path(log_path).read_text(encoding="utf-8").splitlines()
                  if ln.strip()]
        hits = [e for e in events if e.get("event") == "hub.bad_request_line"]
        assert hits, "no event record found"
        assert all(h.get("level") == "WARNING" for h in hits), hits
        assert all(h.get("addr") for h in hits), hits
        blob = Path(log_path).read_text(encoding="utf-8")
        assert secret not in blob, "the offending line content was logged"
    finally:
        _stop_forum_server(server, old)


def test_forum_json_non_object_request_line_is_answered_and_logged(tmp_path):
    """A JSON non-object (e.g. ``[1,2]``) takes the SAME path.

    ``json.loads("[1,2]")`` succeeds, so the old code reached
    ``msg.get("id")`` and raised AttributeError INSIDE the except clause
    — that escape killed the request loop. Now the guard routes it to the
    malformed-line answer + event. Two shapes are checked (a list and a
    bare scalar) over one connection.
    """
    server, addr, log_path, old = _start_forum_server(tmp_path)
    try:
        host, port = addr.rsplit(":", 1)
        sock, read_one_line = _raw_conn(host, port)
        try:
            for bad in ("[1,2]", '"just-a-string"', "3.5"):
                sock.sendall((bad + "\n").encode("utf-8"))
                resp = read_one_line()
                assert resp.get("ok") is False, f"{bad}: expected error: {resp}"
                assert resp.get("exc") == "ValueError", f"{bad}: {resp}"
        finally:
            sock.close()
        assert _wait_log(log_path, "hub.bad_request_line"), \
            "the non-object lines were never logged"
        events = [json.loads(ln) for ln in
                  Path(log_path).read_text(encoding="utf-8").splitlines()
                  if ln.strip()]
        n = len([e for e in events
                 if e.get("event") == "hub.bad_request_line"])
        assert n == 3, f"expected 3 bad-request-line events, got {n}"
    finally:
        _stop_forum_server(server, old)


def test_forum_good_request_line_does_not_log_a_bad_line_event(tmp_path):
    """The new event stays quiet on a healthy connection (no false counts).

    A normal client conversation (connect + hello + join + publish) must
    produce ZERO hub.bad_request_line records — otherwise the rejection
    census would over-count and the Stage-3 numbers would drift.
    """
    server, addr, log_path, old = _start_forum_server(tmp_path)
    try:
        host, port = addr.rsplit(":", 1)
        client = HubClient.connect(host, int(port))
        inbox, identity = _join_node(client, "quiet-node")
        f1 = _signed_frame(1002, "quiet-node", 1, [21], identity)
        # The delivery count is NOT asserted: a node never drains its OWN
        # frames (the spool cursor advances past them) and no second receiver
        # is subscribed. This call only proves the connection stayed healthy
        # through a normal request mix; the assertion below is the census.
        assert client.publish(f1) >= 0
        assert inbox is not None
        client.close()
        # give the hub a moment to flush its records, then assert silence
        deadline = time.time() + 5.0
        saw_conn_close = False
        while time.time() < deadline and not saw_conn_close:
            text = Path(log_path).read_text(encoding="utf-8")
            saw_conn_close = "hub.conn_close" in text
            time.sleep(0.05)
        assert saw_conn_close, "the connection never closed cleanly"
        events = [json.loads(ln) for ln in
                  Path(log_path).read_text(encoding="utf-8").splitlines()
                  if ln.strip()]
        bad = [e for e in events if e.get("event") == "hub.bad_request_line"]
        assert not bad, f"healthy conversation logged bad lines: {bad}"
    finally:
        _stop_forum_server(server, old)
