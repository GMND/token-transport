"""MCP wire-layer test: a REAL MCP client drives the packaged server.

SDK 2.x over stdio — the acceptance demo for issue #33 ("an MCP client can
demonstrably drive the transport").

Spawns `python -m tt_mcp` as a subprocess (PYTHONPATH=repo root, so the test
works with or without `pip install -e .`), then exercises the full MCP
session: initialize -> tools/list -> status -> join -> send -> receive ->
status. Skipped automatically when the `mcp` SDK is not installed (it is an
optional extra: pip install 'ottp[mcp]').
"""
from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

pytest.importorskip("mcp", reason="MCP SDK not installed (optional extra)")

from cryptography.hazmat.primitives.asymmetric.ed25519 import (  # noqa: E402
    Ed25519PrivateKey,
)
from mcp.client.session import ClientSession          # noqa: E402
from mcp.client.stdio import StdioServerParameters, stdio_client  # noqa: E402
from proto.registry import Registry                   # noqa: E402
from proto.transport import (READY_PREFIX, HubClient,  # noqa: E402
                             parse_hub_addr)

REPO = Path(__file__).resolve().parents[1]
QWEN3 = REPO / "registry" / "tokenizers" / "qwen3-tokenizer.json"
QWEN4 = REPO / "registry" / "tokenizers" / "qwen4-tokenizer.json"
REGISTRY = REPO / "registry" / "registry.json"
VOCAB = Registry(REGISTRY).families()["qwen4"].vocab_sha256


def _payload(result):
    """Unwrap a CallToolResult -> JSON payload (v2: snake_case fields)."""
    assert not result.is_error, f"tool call errored: {result.content}"
    assert result.content and result.content[0].type == "text"
    return json.loads(result.content[0].text)


async def _scenario() -> None:
    env = dict(os.environ)
    env["PYTHONPATH"] = str(REPO) + os.pathsep + env.get("PYTHONPATH", "")
    params = StdioServerParameters(
        command=sys.executable,
        args=["-m", "tt_mcp", "--registry", str(REPO / "registry" / "registry.json")],
        env=env,
    )
    async with stdio_client(params) as (read, write):
        async with ClientSession(read, write) as session:
            info = await session.initialize()
            assert info.server_info.name == "ottp"

            tools = await session.list_tools()
            names = {t.name for t in tools.tools}
            assert {"join", "send", "receive", "status"} <= names

            st = _payload(await session.call_tool("status", {}))
            assert st["joined"] is False
            assert st["registry"]["registry_version"] == "0.2"
            assert len(st["registry"]["families"]) == 5

            # send before join -> structured error (contract, not a crash)
            err = _payload(await session.call_tool("send", {"text": "hi"}))
            assert "error" in err

            joined = _payload(await session.call_tool("join", {
                "node_id": "mcp-demo", "family": "qwen3",
                "tokenizer_path": str(QWEN3),
            }))
            assert "error" not in joined
            assert joined["channel"] == 1001
            assert joined["node_id"] == "mcp-demo"

            sent = _payload(await session.call_tool("send", {"text": "hello via MCP"}))
            assert sent["frame_bytes"] > 0 and sent["seq"] == 1

            # the in-process hub does not echo to the sender: empty is correct
            got = _payload(await session.call_tool(
                "receive", {"count": 1, "timeout": 0.3}))
            assert got == {"messages": []}

            st = _payload(await session.call_tool("status", {}))
            assert st["joined"] is True
            assert st["node"]["node_id"] == "mcp-demo"
            assert st["node"]["sent"] == 1
            assert "1001" in st["hub"]["channels"]


def test_mcp_client_drives_transport():
    asyncio.run(_scenario())


def _hub_flag_scenario():
    """--hub: the MCP server joins an INDEPENDENT hub process (issue #72).

    The server kept the in-process hub only until Stage 3; ``--hub`` wires
    the B3-(a) hub-process transport (issue #68) into the MCP surface so
    dogfooding runs can put an MCP node on the real hub process. Proof the
    join crosses the process boundary: an observer control client ON THE
    SAME hub process receives the MCP node's frame while the MCP session
    is alive. After the session the hub's snapshot is live-only: the
    closed MCP connection's subscription is cleaned up (F-316-1).
    """
    env = dict(os.environ)
    env["PYTHONPATH"] = str(REPO) + os.pathsep + env.get("PYTHONPATH", "")
    hub = subprocess.Popen(
        [sys.executable, "-m", "proto.transport", "--host", "127.0.0.1",
         "--port", "0"],
        cwd=str(REPO), stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        text=True, encoding="utf-8", env=env)
    line = hub.stdout.readline()
    assert line.startswith(READY_PREFIX), f"hub did not start: {line!r}"
    addr = line.strip().split()[-1]
    host, port = parse_hub_addr(addr)
    try:
        # observer + inbox on the hub process, armed BEFORE the MCP send
        obs_key = Ed25519PrivateKey.generate()
        ctl = HubClient.connect(host, port)
        q_obs = ctl.join("mcp-hub-observer", 1002,
                         obs_key.public_key().public_bytes_raw().hex(),
                         VOCAB)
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
                        "node_id": "mcp-hub-node", "family": "qwen4",
                        "tokenizer_path": str(QWEN4),
                    }))
                    assert "error" not in joined, joined
                    assert joined["channel"] == 1002
                    sent = _payload(await session.call_tool(
                        "send", {"text": "mcp over the hub process"}))
                    assert sent["seq"] == 1 and sent["frame_bytes"] > 0, sent
                    st = _payload(await session.call_tool("status", {}))
                    assert st["joined"] is True
                    assert "1002" in st["hub"]["channels"]

        asyncio.run(scenario())
        # HUB-SIDE proof: the observer inbox got the MCP node's frame
        frame = q_obs.get(timeout=60)
        assert frame.sender == "mcp-hub-node" and frame.seq == 1, frame
        from tokenizers import Tokenizer
        tok = Tokenizer.from_file(str(QWEN4))
        assert frame.tokens == tok.encode("mcp over the hub process").ids
        # the hub process sees the observer; the MCP node's connection
        # closed when the stdio_client context exited -> the F-316-1
        # cleanup dropped its subscription (live-only snapshot; the
        # delivery above happened WHILE the MCP session was alive)
        subs = ctl.channels()
        assert "mcp-hub-observer" in set(subs.get(1002, [])), subs
        assert "mcp-hub-node" not in set(subs.get(1002, [])), subs
        ctl.close()
    finally:
        if hub.poll() is None:
            hub.terminate()
        hub.wait(timeout=10)


def test_mcp_server_attaches_to_independent_hub():
    # _hub_flag_scenario is sync (spawns processes, then asyncio.run inside)
    _hub_flag_scenario()
