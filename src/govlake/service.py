"""The governed query path.

question or structured request -> resolve -> authorize -> compile -> run -> result + audit event

Every data request produces exactly one audit event, whatever happens. If the event cannot be
written, no data is returned (fail closed).
"""

from __future__ import annotations

import hashlib
import hmac
import logging
import threading
import time
from dataclasses import dataclass, field
from datetime import date, datetime
from decimal import Decimal
from typing import Any, Literal

import duckdb
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.trace import Span, Status, StatusCode
from pydantic import BaseModel

from govlake import lakehouse, telemetry
from govlake.audit import AuditLog, read_events, verify_chain
from govlake.compiler import CompiledQuery, compile_plan
from govlake.config import Principal, Settings
from govlake.governance import Denial, Plan, authorize
from govlake.guard import Rejected, check_sql, estimate_cost, execute_with_timeout
from govlake.policy import Policy
from govlake.policy import load as load_policy
from govlake.resolver import MAX_QUESTION_CHARS, Request, Unresolved, resolve
from govlake.semantic import Dataset, Grain, Metric, SemanticLayer
from govlake.semantic import load as load_semantic

log = logging.getLogger(__name__)

Outcome = Literal["allowed", "denied", "error"]
Cell = str | int | float | bool | None


class QueryResult(BaseModel):
    outcome: Outcome
    reason_code: str | None = None
    message: str | None = None
    target: str | None = None
    kind: Literal["metric", "dataset"] | None = None
    dimensions: list[str] = []
    grain: str | None = None
    filters: dict[str, Any] = {}
    row_filters: list[str] = []
    masked_columns: list[dict[str, str]] = []
    suppressed_cells: int = 0
    cost_estimate: int | None = None
    sql: str | None = None
    columns: list[str] = []
    rows: list[list[Cell]] = []
    candidates: list[str] = []
    audit_event_id: str | None = None


class AuditReadResult(BaseModel):
    outcome: Outcome
    reason_code: str | None = None
    message: str | None = None
    chain_intact: bool | None = None
    chain_broken_at_line: int | None = None
    total_events: int = 0
    events: list[dict[str, Any]] = []
    audit_event_id: str | None = None


class DefinitionInfo(BaseModel):
    name: str
    kind: Literal["metric", "dataset"]
    description: str
    dimensions: list[str] = []
    grains: list[str] = []
    columns: dict[str, str] = {}  # column -> how it is returned to this role
    synonyms: list[str] = []


@dataclass
class _Attempt:
    """What is known about a request so far; an error keeps it for the audit event."""

    request: Request | None = None
    plan: Plan | None = None
    query: CompiledQuery | None = None
    extra: dict[str, Any] = field(default_factory=dict)


def _cell(value: object) -> Cell:
    if value is None or isinstance(value, str | int | float | bool):
        return value
    if isinstance(value, Decimal):
        return float(value)
    if isinstance(value, datetime | date):
        return value.isoformat()
    return str(value)


class GovernedQueryService:
    def __init__(
        self,
        settings: Settings,
        layer: SemanticLayer | None = None,
        policy: Policy | None = None,
        tracer_provider: TracerProvider | None = None,
    ) -> None:
        self.settings = settings
        self.layer = layer or load_semantic()
        self.policy = policy or load_policy()
        self.audit = AuditLog(settings.audit_log)
        self._provider = tracer_provider or telemetry.build_provider(settings)
        self.tracer = telemetry.tracer(self._provider)
        self._con: duckdb.DuckDBPyConnection | None = None
        self._lock = threading.Lock()

    # --- engine -------------------------------------------------------------------------------

    def _connection(self) -> duckdb.DuckDBPyConnection:
        if self._con is None:
            self._con = lakehouse.connect(self.settings, sorted(self.layer.sources))
        return self._con

    def close(self) -> None:
        if self._con is not None:
            self._con.close()
            self._con = None
        self._provider.force_flush()

    def _run(self, plan: Plan, query: CompiledQuery, attempt: _Attempt) -> list[list[Cell]]:
        """Static check, cost cap, then execution under a time limit. Raises Rejected."""
        check_sql(query.sql, plan, self.policy)
        params = list(query.params)
        with self._lock:
            cursor = self._connection().cursor()
            try:
                cost = estimate_cost(cursor, query.sql, params, {plan.target.source})
                attempt.extra["cost_estimate"] = cost
                if cost > self.settings.max_scan_rows:
                    raise Rejected(
                        "COST_EXCEEDED",
                        f"Estimated {cost:,} rows exceeds the cap of "
                        f"{self.settings.max_scan_rows:,}.",
                    )
                rows = execute_with_timeout(
                    cursor, query.sql, params, self.settings.query_timeout_s
                )
            finally:
                cursor.close()
        return [[_cell(v) for v in row] for row in rows]

    # --- metadata -----------------------------------------------------------------------------

    def describe(self, principal: Principal | None = None) -> list[DefinitionInfo]:
        """The metrics and datasets this principal's role may query, and how columns return."""
        who = principal or self.settings.principal
        role = self.policy.role(who.role)
        if role is None:
            return []
        infos: list[DefinitionInfo] = []
        for t in self.layer.targets:
            if t.name not in (role.metrics if isinstance(t, Metric) else role.datasets):
                continue
            if isinstance(t, Metric):
                infos.append(
                    DefinitionInfo(
                        name=t.name,
                        kind="metric",
                        description=t.description,
                        dimensions=[d.name for d in t.dimensions],
                        grains=list(t.time.grains),
                        synonyms=list(t.synonyms),
                    )
                )
            else:
                infos.append(self._describe_dataset(t))
        return infos

    def _describe_dataset(self, d: Dataset) -> DefinitionInfo:
        columns = {c.name: self.policy.rule(d.source, c.column).mask for c in d.columns}
        return DefinitionInfo(
            name=d.name,
            kind="dataset",
            description=d.description,
            columns={k: ("forbidden" if v == "forbid" else v) for k, v in columns.items()},
            synonyms=list(d.synonyms),
        )

    # --- data requests ------------------------------------------------------------------------

    def ask(self, question: str, principal: Principal | None = None) -> QueryResult:
        """Plain-English entry point."""
        resolved = resolve(question, self.layer)
        return self._handle(question[:MAX_QUESTION_CHARS], resolved, principal, "ask")

    def query(
        self,
        name: str,
        dimensions: list[str] | None = None,
        columns: list[str] | None = None,
        grain: Grain | None = None,
        year: int | None = None,
        principal: Principal | None = None,
    ) -> QueryResult:
        """Structured entry point: the same governance, without the resolver."""
        request = Request(name, tuple(dimensions or ()), tuple(columns or ()), grain, year)
        return self._handle(None, request, principal, "query_metric")

    def _handle(
        self,
        question: str | None,
        resolved: Request | Unresolved,
        principal: Principal | None,
        tool: str,
    ) -> QueryResult:
        who = principal or self.settings.principal
        started = time.perf_counter()
        attempt = _Attempt()
        with self.tracer.start_as_current_span(f"govlake.{tool}") as span:
            try:
                result = self._execute(resolved, who, attempt)
            except Exception:
                log.exception("%s failed", tool)
                result = self._describe_attempt(attempt).model_copy(
                    update={
                        "outcome": "error",
                        "reason_code": "INTERNAL_ERROR",
                        "message": "Query failed.",
                    },
                )
            query = attempt.query
            fields = {
                "question": question,
                "request": _request_dict(attempt.request),
                "resolved_target": result.target,
                "generated_sql": query.sql if query else None,
                "sql_params": [str(p) for p in query.params] if query else [],
                "row_filters_applied": result.row_filters,
                "masked_columns": result.masked_columns,
                "rows_returned": len(result.rows),
                "duration_ms": round((time.perf_counter() - started) * 1000, 2),
                "outcome": result.outcome,
                "reason_code": result.reason_code,
                **attempt.extra,
            }
            event = self._record(who, tool, fields, span)
            if event is None:
                return QueryResult(
                    outcome="error",
                    reason_code="AUDIT_UNAVAILABLE",
                    message="Audit log unavailable.",
                )
            return result.model_copy(update={"audit_event_id": event["event_id"]})

    def _execute(
        self, resolved: Request | Unresolved, who: Principal, attempt: _Attempt
    ) -> QueryResult:
        if isinstance(resolved, Unresolved):
            return QueryResult(
                outcome="denied",
                reason_code="METRIC_NOT_FOUND",
                message=resolved.reason,
                candidates=list(resolved.candidates),
            )
        attempt.request = resolved
        decision = authorize(resolved, who, self.layer, self.policy)
        if isinstance(decision, Denial):
            return self._describe_attempt(attempt).model_copy(
                update={
                    "outcome": "denied",
                    "reason_code": decision.reason_code,
                    "message": decision.message,
                },
            )
        attempt.plan = decision
        attempt.query = compile_plan(decision)
        try:
            rows = self._run(decision, attempt.query, attempt)
        except Rejected as rejected:
            return self._describe_attempt(attempt).model_copy(
                update={
                    "outcome": "denied",
                    "reason_code": rejected.reason_code,
                    "message": rejected.message,
                },
            )
        rows = self._pseudonymize(decision, rows)
        rows, suppressed = self._suppress(attempt.query, rows)
        attempt.extra["suppressed_cells"] = suppressed
        return self._describe_attempt(attempt).model_copy(
            update={"outcome": "allowed", "rows": rows, "suppressed_cells": suppressed}
        )

    def _pseudonymize(self, plan: Plan, rows: list[list[Cell]]) -> list[list[Cell]]:
        """Replace raw identifiers with keyed tokens before rows leave the service."""
        idx = [i for i, o in enumerate(plan.outputs) if o.mask == "pseudonymize"]
        if not idx:
            return rows
        key = self.settings.pseudonym_key

        def token(v: Cell) -> Cell:
            if v is None:
                return None
            digest = hmac.new(key, str(v).encode("utf-8"), hashlib.sha256).hexdigest()
            return "p_" + digest[:16]

        return [[token(v) if i in idx else v for i, v in enumerate(row)] for row in rows]

    def _suppress(
        self, query: CompiledQuery, rows: list[list[Cell]]
    ) -> tuple[list[list[Cell]], int]:
        """Null the measure in any cell covering fewer than min_cell_size subjects."""
        if not query.subjects_column:
            return rows, 0
        out: list[list[Cell]] = []
        suppressed = 0
        for *visible, subjects in rows:
            if not isinstance(subjects, int) or subjects < self.policy.min_cell_size:
                visible[-1] = None
                suppressed += 1
            out.append(visible)
        return out, suppressed

    def _describe_attempt(self, attempt: _Attempt) -> QueryResult:
        r, plan, query = attempt.request, attempt.plan, attempt.query
        target = self.layer.get(r.target) if r else None
        return QueryResult(
            outcome="error",
            target=r.target if r else None,
            kind=target.kind if target else None,
            dimensions=list(r.dimensions) if r else [],
            grain=r.grain if r else None,
            filters={"year": r.year} if r and r.year is not None else {},
            row_filters=[f"{plan.row_filter.column} = ?"] if plan and plan.row_filter else [],
            masked_columns=plan.masked if plan else [],
            cost_estimate=attempt.extra.get("cost_estimate"),
            sql=query.sql if query else None,
            columns=list(query.columns) if query else [],
        )

    def _record(
        self, who: Principal, tool: str, fields: dict[str, Any], span: Span
    ) -> dict[str, Any] | None:
        """Write the audit event, then annotate the span. None means: do not answer.

        The span is annotated after the write so it can carry the event id. Tracing problems
        are swallowed; the audit log is the record of truth.
        """
        ctx = span.get_span_context()
        try:
            event = self.audit.record(
                {
                    "user_id": who.user_id,
                    "role": who.role,
                    "organization": who.organization,
                    "tool": tool,
                    **fields,
                    "policy_version": self.policy.fingerprint,
                    "trace_id": f"{ctx.trace_id:032x}" if ctx.is_valid else None,
                    "span_id": f"{ctx.span_id:016x}" if ctx.is_valid else None,
                }
            )
        except Exception:
            log.exception("audit write failed")
            span.set_status(Status(StatusCode.ERROR, "audit unavailable"))
            return None
        try:
            _annotate(span, event)
        except Exception:
            log.exception("could not annotate span")
        return event

    def audit_refused_call(
        self, tool: str, arguments: Any, reason_code: str, message: str
    ) -> dict[str, Any] | None:
        """Audit a tool call the MCP layer refused before our code ran (bad arguments, unknown
        tool). The arguments are kept as evidence, truncated, since they may be hostile."""
        who = self.settings.principal
        with self.tracer.start_as_current_span("govlake.refused_call") as span:
            return self._record(
                who,
                tool,
                {
                    "request": {"arguments": repr(arguments)[:MAX_QUESTION_CHARS]},
                    "rows_returned": 0,
                    "outcome": "denied",
                    "reason_code": reason_code,
                    "message": message[:500],
                },
                span,
            )

    # --- audit log access ---------------------------------------------------------------------

    def read_audit(self, limit: int = 20, principal: Principal | None = None) -> AuditReadResult:
        """Recent audit events and whether the hash chain is intact.

        Only roles with audit_log may read. Every read, allowed or not, is itself audited.
        """
        who = principal or self.settings.principal
        role = self.policy.role(who.role)
        limit = max(1, min(limit, 200))
        with self.tracer.start_as_current_span("govlake.read_audit") as span:
            if role is None or not role.audit_log:
                result = AuditReadResult(
                    outcome="denied",
                    reason_code="ROLE_FORBIDDEN",
                    message=f"Role {who.role!r} may not read the audit log.",
                )
            else:
                path = self.settings.audit_log
                events = read_events(path) if path.exists() else []
                broken = verify_chain(path) if path.exists() else None
                result = AuditReadResult(
                    outcome="allowed",
                    chain_intact=broken is None,
                    chain_broken_at_line=broken,
                    total_events=len(events),
                    events=events[-limit:],
                )
            fields = {
                "request": {"limit": limit},
                "rows_returned": len(result.events),
                "outcome": result.outcome,
                "reason_code": result.reason_code,
            }
            event = self._record(who, "read_audit", fields, span)
            if event is None:
                return AuditReadResult(
                    outcome="error",
                    reason_code="AUDIT_UNAVAILABLE",
                    message="Audit log unavailable.",
                )
            return result.model_copy(update={"audit_event_id": event["event_id"]})


# Audit field -> span attribute, using OpenTelemetry semantic-convention names where they exist.
_SPAN_ATTRIBUTES = {
    "user_id": "enduser.id",
    "role": "govlake.role",
    "organization": "govlake.organization",
    "tool": "govlake.tool",
    "question": "govlake.question",
    "resolved_target": "govlake.target",
    "generated_sql": "db.query.text",
    "rows_returned": "db.response.returned_rows",
    "suppressed_cells": "govlake.suppressed_cells",
    "cost_estimate": "govlake.cost_estimate",
    "outcome": "govlake.outcome",
    "reason_code": "govlake.reason_code",
    "policy_version": "govlake.policy_version",
    "event_id": "govlake.audit_event_id",
}


def _annotate(span: Span, event: dict[str, Any]) -> None:
    span.set_attribute("db.system.name", "duckdb")
    for key, attr in _SPAN_ATTRIBUTES.items():
        value = event.get(key)
        if value is not None:
            span.set_attribute(attr, value)
    masked = [f"{m['column']}:{m['mask']}" for m in event.get("masked_columns") or []]
    span.set_attribute("govlake.masked_columns", masked)
    span.set_attribute("govlake.row_filters", list(event.get("row_filters_applied") or []))
    if event.get("outcome") == "error":
        span.set_status(Status(StatusCode.ERROR, str(event.get("reason_code"))))


def _request_dict(r: Request | None) -> dict[str, Any] | None:
    if r is None:
        return None
    return {
        "target": r.target,
        "dimensions": list(r.dimensions),
        "columns": list(r.columns),
        "grain": r.grain,
        "year": r.year,
    }
