"""MCP wire-layer test: a REAL MCP client drives the packaged server.

SDK 2.x over stdio — the acceptance demo for issue #33 ("an MCP client can
demonstrably drive the transport").

Spawns `python -m tt_mcp` as a subprocess (PYTHONPATH=repo root, so the test
works with or without `pip install -e .`), then exercises the full MCP
session: initialize -> tools/list -> status -> join -> send -> receive ->
status. Skipped automatically when the `mcp` SDK is not installed (it is an
optional extra: pip install 'token-transport[mcp]').
"""
from __future__ import annotations

import asyncio
import json
import os
import sys
from pathlib import Path

import pytest

pytest.importorskip("mcp", reason="MCP SDK not installed (optional extra)")

from mcp.client.session import ClientSession          # noqa: E402
from mcp.client.stdio import StdioServerParameters, stdio_client  # noqa: E402

REPO = Path(__file__).resolve().parents[1]
QWEN3 = REPO / "registry" / "tokenizers" / "qwen3-tokenizer.json"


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
            assert info.server_info.name == "token-transport"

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
