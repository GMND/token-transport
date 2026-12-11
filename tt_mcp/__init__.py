"""token-transport MCP server — token-level transport for any MCP client.

Thin MCP wire layer (tt_mcp.server) over a dependency-free session core
(tt_mcp.session.TransportSession) that wraps the proto/ reference
implementation. Run: python -m tt_mcp --registry registry/registry.json
"""

__version__ = "0.2.0"
