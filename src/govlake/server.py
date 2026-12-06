"""MCP server wiring. Tools are registered here; governance lives in its own modules."""

from __future__ import annotations

from typing import Literal, TypedDict

from mcp.server.mcpserver import MCPServer
from pydantic import BaseModel

from govlake import __version__
from govlake.config import Settings
from govlake.service import AuditReadResult, DefinitionInfo, GovernedQueryService, QueryResult

INSTRUCTIONS = (
    "Governed access to a synthetic healthcare lakehouse. You cannot send SQL. "
    "Call list_metrics to see what your role may query, then ask in plain English or use "
    "query_metric. Identifiers are masked or withheld, and every data request is audited."
)


class Health(TypedDict):
    status: str
    version: str


class Catalog(BaseModel):
    role: str
    definitions: list[DefinitionInfo]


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
            "List the metrics and datasets your role may query, with their dimensions, grains "
            "and columns. Dataset columns show how each is returned (e.g. 'initial', 'year', "
            "'forbidden')."
        )
    )
    def list_metrics() -> Catalog:
        return Catalog(role=svc.settings.principal.role, definitions=svc.describe())

    @server.tool(description="Describe one metric or dataset your role may query.")
    def describe_metric(name: str) -> DefinitionInfo | None:
        return next((d for d in svc.describe() if d.name == name), None)

    @server.tool(
        description=(
            "Ask a plain-English question about a defined metric or dataset, e.g. "
            "'How many encounters per month in 2025 by payer?'. The server maps it to a "
            "definition, applies your role's rules, generates SQL itself, and returns the SQL, "
            "the result, any masking applied, and an audit id. Denials include a reason_code."
        )
    )
    def ask(question: str) -> QueryResult:
        return svc.ask(question)

    @server.tool(
        description=(
            "Structured form of ask: name a metric or dataset from list_metrics, plus "
            "dimensions (metrics), columns (datasets), an optional grain and year."
        )
    )
    def query_metric(
        name: str,
        dimensions: list[str] | None = None,
        columns: list[str] | None = None,
        grain: Literal["month", "year"] | None = None,
        year: int | None = None,
    ) -> QueryResult:
        return svc.query(name, dimensions, columns, grain, year)

    @server.tool(
        description=(
            "Auditor role only: the most recent audit events (newest last) and whether the "
            "audit log's hash chain is intact. Reading the log is itself audited."
        )
    )
    def read_audit(limit: int = 20) -> AuditReadResult:
        return svc.read_audit(limit)

    return server
