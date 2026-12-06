"""The governed query path: question -> metric request -> SQL -> DuckDB -> result + audit event."""

from __future__ import annotations

import logging
import threading
import time
from datetime import date, datetime
from decimal import Decimal
from typing import Any, Literal

import duckdb
from pydantic import BaseModel

from govlake import lakehouse
from govlake.audit import AuditLog
from govlake.compiler import CompiledQuery, compile_request
from govlake.config import Principal, Settings
from govlake.resolver import MAX_QUESTION_CHARS, MetricRequest, Unresolved, resolve
from govlake.semantic import SemanticLayer
from govlake.semantic import load as load_semantic

log = logging.getLogger(__name__)

Outcome = Literal["allowed", "denied", "error"]
Cell = str | int | float | bool | None


class AskResult(BaseModel):
    outcome: Outcome
    reason_code: str | None = None
    message: str | None = None
    metric: str | None = None
    dimensions: list[str] = []
    grain: str | None = None
    filters: dict[str, Any] = {}
    sql: str | None = None
    columns: list[str] = []
    rows: list[list[Cell]] = []
    candidates: list[str] = []
    audit_event_id: str | None = None


def _cell(value: object) -> Cell:
    if value is None or isinstance(value, str | int | float | bool):
        return value
    if isinstance(value, Decimal):
        return float(value)
    if isinstance(value, datetime | date):
        return value.isoformat()
    return str(value)


class GovernedQueryService:
    def __init__(self, settings: Settings, layer: SemanticLayer | None = None) -> None:
        self.settings = settings
        self.layer = layer or load_semantic()
        self.audit = AuditLog(settings.audit_log)
        self._con: duckdb.DuckDBPyConnection | None = None
        self._lock = threading.Lock()

    def _connection(self) -> duckdb.DuckDBPyConnection:
        if self._con is None:
            self._con = lakehouse.connect(self.settings, sorted(self.layer.sources))
        return self._con

    def close(self) -> None:
        if self._con is not None:
            self._con.close()
            self._con = None

    def _run(self, query: CompiledQuery) -> list[list[Cell]]:
        with self._lock:
            cursor = self._connection().cursor()
            try:
                rows = cursor.execute(query.sql, list(query.params)).fetchall()
            finally:
                cursor.close()
        return [[_cell(v) for v in row] for row in rows]

    def ask(
        self, question: str, principal: Principal | None = None, client: str = "mcp"
    ) -> AskResult:
        who = principal or self.settings.principal
        started = time.perf_counter()
        query: CompiledQuery | None = None
        # What we know about the request so far; an error keeps it for the audit event.
        planned = AskResult(outcome="error")

        try:
            resolved = resolve(question, self.layer)
            if isinstance(resolved, Unresolved):
                result = AskResult(
                    outcome="denied",
                    reason_code="METRIC_NOT_FOUND",
                    message=resolved.reason,
                    candidates=list(resolved.candidates),
                )
            else:
                # Describe the request and compile it before running, so a failed run is still
                # audited with the metric and the SQL it tried.
                planned, query = self._plan(resolved)
                result = planned.model_copy(update={"rows": self._run(query)})
        except Exception:
            log.exception("ask failed")
            result = planned.model_copy(
                update={
                    "outcome": "error",
                    "reason_code": "INTERNAL_ERROR",
                    "message": "Query failed.",
                },
            )

        try:
            event = self.audit.record(
                {
                    "user_id": who.user_id,
                    "role": who.role,
                    "client": client,
                    "question": question[:MAX_QUESTION_CHARS],
                    "resolved_metric": result.metric,
                    "dimensions": result.dimensions,
                    "grain": result.grain,
                    "filters": result.filters,
                    "generated_sql": query.sql if query else None,
                    "sql_params": [str(p) for p in query.params] if query else [],
                    "rows_returned": len(result.rows),
                    "duration_ms": round((time.perf_counter() - started) * 1000, 2),
                    "outcome": result.outcome,
                    "reason_code": result.reason_code,
                }
            )
        except Exception:
            # Fail closed: an answer that cannot be audited is not returned.
            log.exception("audit write failed")
            return AskResult(
                outcome="error", reason_code="AUDIT_UNAVAILABLE", message="Audit log unavailable."
            )

        return result.model_copy(update={"audit_event_id": event["event_id"]})

    def _plan(self, request: MetricRequest) -> tuple[AskResult, CompiledQuery]:
        metric = self.layer.get(request.metric)
        if metric is None:  # resolver only returns names from the layer; guard anyway
            raise LookupError(request.metric)
        query = compile_request(request, metric)
        planned = AskResult(
            outcome="allowed",
            metric=metric.name,
            dimensions=list(request.dimensions),
            grain=request.grain,
            filters={"year": request.year} if request.year is not None else {},
            sql=query.sql,
            columns=list(query.columns),
        )
        return planned, query
