"""MCP server wiring. Tools are registered here; governance lives in its own modules."""

from __future__ import annotations

from typing import Any, Literal, TypedDict

from mcp.server.context import CallNext, HandlerResult, ServerMiddleware, ServerRequestContext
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


class AuditRefusedCalls(ServerMiddleware[Any]):
    """Audit tool calls the SDK refuses before our tools run.

    Malformed arguments and unknown tools never reach the service, so without this they would
    be blocked but not logged. Our own tools never return is_error, so an error result (or a
    raised error) on tools/call means the call was refused upstream of governance.
    """

    def __init__(self, service: GovernedQueryService) -> None:
        self.service = service

    async def __call__(
        self, ctx: ServerRequestContext[Any, Any], call_next: CallNext
    ) -> HandlerResult:
        if ctx.method != "tools/call":
            return await call_next(ctx)
        params = ctx.params or {}
        name = params.get("name")
        tool = name if isinstance(name, str) else "<missing>"
        arguments = params.get("arguments")
        try:
            result = await call_next(ctx)
        except Exception as err:
            self.service.audit_refused_call(tool, arguments, "INVALID_REQUEST", str(err))
            raise
        if _is_error(result):
            known = tool in TOOL_NAMES
            self.service.audit_refused_call(
                tool,
                arguments,
                "INVALID_REQUEST" if known else "UNKNOWN_TOOL",
                _error_text(result),
            )
        return result


def _is_error(result: HandlerResult) -> bool:
    if isinstance(result, dict):
        return bool(result.get("isError") or result.get("is_error"))
    return bool(getattr(result, "is_error", False))


def _error_text(result: HandlerResult) -> str:
    content = (
        result.get("content") if isinstance(result, dict) else getattr(result, "content", None)
    )
    try:
        first = (content or [])[0]
        text = first.get("text") if isinstance(first, dict) else getattr(first, "text", "")
        return str(text)
    except (IndexError, TypeError):
        return "refused"


TOOL_NAMES = frozenset(
    {"health", "list_metrics", "describe_metric", "ask", "query_metric", "read_audit"}
)


def build_server(service: GovernedQueryService | None = None) -> MCPServer:
    """Create the MCP server with all tools registered."""
    svc = service or GovernedQueryService(Settings.from_env())
    server: MCPServer = MCPServer(
        name="govlake",
        version=__version__,
        instructions=INSTRUCTIONS,
        middleware=[AuditRefusedCalls(svc)],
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
