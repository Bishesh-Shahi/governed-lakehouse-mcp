"""MCP server wiring. Tools are registered here; governance lives in its own modules."""

from __future__ import annotations

from typing import TypedDict

from mcp.server.mcpserver import MCPServer

from govlake import __version__
from govlake.config import Settings
from govlake.service import AskResult, GovernedQueryService

INSTRUCTIONS = (
    "Governed access to a synthetic healthcare lakehouse. You cannot send SQL. "
    "Ask questions about defined metrics; every request is audited."
)


class Health(TypedDict):
    status: str
    version: str


def build_server(service: GovernedQueryService | None = None) -> MCPServer:
    """Create the MCP server with all tools registered."""
    svc = service or GovernedQueryService(Settings.from_env())
    server: MCPServer = MCPServer(
        name="govlake",
        version=__version__,
        instructions=INSTRUCTIONS,
    )

    @server.tool(description="Report that the server is up, and its version.")
    def health() -> Health:
        return {"status": "ok", "version": __version__}

    @server.tool(
        description=(
            "Ask a plain-English question about a defined metric, e.g. "
            "'How many encounters per month in 2025 by payer?'. The server maps it to a metric "
            "definition, generates SQL itself, and returns the SQL, the result and an audit id. "
            "If no metric matches, nothing runs and the closest metrics are returned."
        )
    )
    def ask(question: str) -> AskResult:
        return svc.ask(question)

    return server
