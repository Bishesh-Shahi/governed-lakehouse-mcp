"""MCP server wiring. Tools are registered here; governance lives in its own modules."""

from __future__ import annotations

from typing import TypedDict

from mcp.server.mcpserver import MCPServer

from govlake import __version__

INSTRUCTIONS = (
    "Governed access to a synthetic healthcare lakehouse. You cannot send SQL. "
    "Ask for defined metrics; identifiers are always masked and every request is audited."
)


class Health(TypedDict):
    status: str
    version: str


def build_server() -> MCPServer:
    """Create the MCP server with all tools registered."""
    server: MCPServer = MCPServer(
        name="govlake",
        version=__version__,
        instructions=INSTRUCTIONS,
    )

    @server.tool(description="Report that the server is up, and its version.")
    def health() -> Health:
        return {"status": "ok", "version": __version__}

    return server
