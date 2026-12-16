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
import subprocess
import sys
from pathlib import Path

import pytest

from proto.framing import (VERSION_V2, decode_frame, encode_frame,
                           encode_frame_v2, frame_v2_prefix)
from proto.forum import (FORUM_KEYS, ForumError, ForumServer,
                         load_forum_config, validate_node_id)
from proto.hub import StrictChannelError
from proto.registry import Registry
from proto.transport import HubClient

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
    cfg_path = Path(spool_dir).parent / "forum-live.json"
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


def _payload(result):
    """Unwrap a CallToolResult -> JSON payload (v2: snake_case fields)."""
    assert not result.is_error, f"tool call errored: {result.content}"
    assert result.content and result.content[0].type == "text"
    return json.loads(result.content[0].text)
