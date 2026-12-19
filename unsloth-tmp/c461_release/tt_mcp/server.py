"""MCP server for ottp (stdio transport).

Exposes a TransportSession as four MCP tools — join / send / receive / status —
so any MCP-capable agent framework can drive the token-level transport
(spec: spec/SPEC.md; wire format v0.1, registry v0.2).

Run:
    python -m tt_mcp --registry registry/registry.json [--node-config cfg.json]
        [--hub HOST:PORT]

``--hub`` attaches the session to an INDEPENDENT localhost hub process over
the loopback JSONL transport (the same shape the CLI's ``--hub`` flag
drives; issue #68 / ROADMAP B3-(a)) — exposed on the server since issue
#72 so dogfooding/Stage-3 runs can put an MCP node on the real hub
process. Without it the session keeps the in-process hub (prototype scope,
spec gap G3).

All protocol/log messages go to stderr — stdout is the MCP channel.
"""
from __future__ import annotations

import argparse
import asyncio
import sys

from proto.autostart import AutostartError, attach_session_hub
from proto.bundled import REGISTRY_ENV, registry_source, resolve_registry_path
from proto.transport import TransportError

from . import __version__
from .session import TransportSession

SERVER_NAME = "ottp"
SERVER_INSTRUCTIONS = (
    "Token-level transport for open-weight LLM agents. Join a channel with a "
    "registry-pinned tokenizer (join), exchange raw token IDs (send/receive — "
    "bit-exact, no re-tokenization), inspect the session (status). Every tool "
    "returns a JSON object; failures return {\"error\": ...} instead of raising."
)


def build_server(session: TransportSession):
    """Create the MCPServer wiring around a session.

    The MCP import is checked lazily so the session core stays MCP-free.
    """
    try:
        from mcp.server.mcpserver import MCPServer
    except ModuleNotFoundError as e:  # pragma: no cover
        raise SystemExit(
            "the MCP SDK is required for the server: "
            "pip install 'ottp[mcp]'"
        ) from e

    server = MCPServer(
        name=SERVER_NAME,
        version=__version__,
        instructions=SERVER_INSTRUCTIONS,
    )

    @server.tool(
        name="join",
        description=(
            "Join the transport as a node: verifies the tokenizer file "
            "against the registry SHA-256 pin for `family`, generates an "
            "Ed25519 identity and registers with the hub on the family "
            "channel. Replaces any previously joined node. `tokenizer_path` "
            "may name a file that does not exist on disk — the tokenizer "
            "bundled in the package for `family` is used instead (offline, "
            "no repo clone); the pin check is unchanged either way."
        ),
    )
    async def join(node_id: str, family: str, tokenizer_path: str) -> dict:
        return await asyncio.to_thread(
            session.join, node_id, family, tokenizer_path)

    @server.tool(
        name="send",
        description=(
            "Publish a message on the joined channel. Provide exactly one of "
            "`text` (tokenized with the family tokenizer) or `token_ids` "
            "(raw ids — the transport primitive). Returns frame size and seq."
        ),
    )
    async def send(text: str | None = None, token_ids: list[int] | None = None) -> dict:
        return await asyncio.to_thread(session.send, text, token_ids)

    @server.tool(
        name="receive",
        description=(
            "Wait for incoming frames on the joined channel; returns "
            "{\"messages\": [...]} with decoded text + token ids + sender/seq "
            "per frame. Waits up to `timeout` seconds for the first frame, "
            "then drains up to `count`. Empty messages = nothing arrived yet."
        ),
    )
    async def receive(count: int = 1, timeout: float = 1.0) -> dict:
        got = await asyncio.to_thread(session.receive, count, timeout)
        if isinstance(got, dict) and "error" in got:   # error contract passthrough
            return got
        return {"messages": got}                        # uniform object contract

    @server.tool(
        name="status",
        description=(
            "Session state: joined node identity (id/family/channel/key/seq), "
            "counters, registry families with hash pins, hub channels and "
            "delivery/rejection counts."
        ),
    )
    async def status() -> dict:
        st = session.status()
        # which pin table this session runs against: bundled / env / local /
        # explicit (item 2.1 — the refresh path must be visible to the client)
        st["registry"]["source"] = registry_source(session.registry_path)
        return st

    return server


def main(argv=None) -> None:
    """CLI entry point: build the session (optionally auto-join) and serve stdio."""
    ap = argparse.ArgumentParser(
        prog="ottp-mcp",
        description=(
            "MCP server (stdio) for ottp: bit-exact token-ID "
            "exchange between agents that share a tokenizer family."
        ),
    )
    ap.add_argument("--registry", default=None,
                    help="path to registry.json; default: $OTTP_REGISTRY, then "
                         "./registry/registry.json, then the registry baseline "
                         "bundled in the package")
    ap.add_argument("--node-config", default=None,
                    help="node config JSON to auto-join at startup")
    ap.add_argument("--hub", default=None,
                    help="HOST:PORT of an independent localhost hub process "
                         "(issue #68 / B3-(a); issue #72); default: "
                         "in-process hub (prototype scope, spec gap G3). "
                         "A loopback --hub address that is not reachable at "
                         "start auto-spawns the local hub daemon "
                         "(`ottp up`; OD-ALLINONE-01 item 2.3 — the daemon "
                         "is a detached process, never a thread in here); "
                         "set OTTP_MCP_AUTOSTART=0 to opt out")
    ap.add_argument("--version", action="version",
                    version=f"ottp {__version__}")
    args = ap.parse_args(argv)

    # Registry resolution (OD-ALLINONE-01 item 2.1): --registry, then
    # $OTTP_REGISTRY, then ./registry/registry.json, then the baseline shipped
    # inside the package. An MCP client that only has the installed package
    # still gets the full family table, offline.
    registry_path = resolve_registry_path(args.registry)
    if not registry_path.exists():
        ap.error(f"registry not found: {registry_path} (pass --registry, or set "
                 f"{REGISTRY_ENV})")

    try:
        # Auto-start hook (OD-ALLINONE-01 item 2.3): a loopback --hub
        # address with nothing behind it spawns the detached hub daemon
        # (zero-action first run); remote hubs and reachable hubs are
        # attached as-is; no --hub keeps the in-process hub unchanged.
        hub = attach_session_hub(args.hub)
    except AutostartError as e:
        ap.error(str(e))
    except TransportError as e:
        ap.error(f"hub connection error: {e}")

    try:
        session = TransportSession(registry_path, hub_addr=args.hub, hub=hub)
    except TransportError as e:    # unreachable: the hook connected already
        ap.error(f"hub connection error: {e}")

    if args.node_config:
        result = session.join_from_config(args.node_config)
        if "error" in result:
            ap.error(f"auto-join failed: {result['error']}")
        print(f"[ottp-mcp] joined as {result['node_id']!r} "
              f"on channel {result['channel']} ({result['family']})",
              file=sys.stderr)

    build_server(session).run()  # stdio


if __name__ == "__main__":
    main()
