"""The thin slice, end to end through a real MCP client: question -> SQL -> DuckDB -> audit.

Expected values come from the Iceberg table via plain Python, not from SQL, so a compiler bug
cannot hide by being repeated in the oracle.
"""

from __future__ import annotations

import asyncio
from collections import Counter
from typing import Any

import pytest
from mcp import Client
from mcp.types import CallToolResult

from govlake import lakehouse
from govlake.audit import read_events, verify_chain
from govlake.config import Settings
from govlake.server import build_server
from govlake.service import GovernedQueryService


def call_ask(service: GovernedQueryService, question: str) -> dict[str, Any]:
    async def go() -> CallToolResult:
        async with Client(build_server(service)) as client:
            result = await client.call_tool("ask", {"question": question})
        assert isinstance(result, CallToolResult)
        return result

    result = asyncio.run(go())
    assert not result.is_error
    content: dict[str, Any] | None = result.structured_content
    assert content is not None
    return content


def oracle_monthly_counts(settings: Settings, year: int) -> list[list[Any]]:
    """Monthly encounter counts, with cells under 11 distinct patients suppressed to None."""
    rows = lakehouse.read_table(settings, "encounters").to_pylist()
    counts: Counter[str] = Counter()
    patients: dict[str, set[str]] = {}
    for r in rows:
        if r["start"].year == year:
            month = r["start"].date().replace(day=1).isoformat()
            counts[month] += 1
            patients.setdefault(month, set()).add(r["patient"])
    return [
        [month, n if len(patients[month]) >= 11 else None] for month, n in sorted(counts.items())
    ]


def test_tools_are_listed(service: GovernedQueryService) -> None:
    async def go() -> list[str]:
        async with Client(build_server(service)) as client:
            return [t.name for t in (await client.list_tools()).tools]

    assert sorted(asyncio.run(go())) == [
        "ask",
        "describe_metric",
        "health",
        "list_metrics",
        "query_metric",
        "read_audit",
    ]


def test_question_becomes_sql_result_and_audit_entry(
    service: GovernedQueryService, settings: Settings
) -> None:
    out = call_ask(service, "How many encounters per month in 2025?")

    assert out["outcome"] == "allowed"
    assert out["target"] == "encounter_count"
    assert out["kind"] == "metric"
    assert out["columns"] == ["month", "encounter_count"]
    assert out["rows"] == oracle_monthly_counts(settings, 2025)

    events = read_events(settings.audit_log)
    assert len(events) == 1
    event = events[0]
    assert event["event_id"] == out["audit_event_id"]
    assert event["generated_sql"] == out["sql"]
    assert event["sql_params"] == ["2025-01-01 00:00:00", "2026-01-01 00:00:00"]
    assert event["outcome"] == "allowed"
    assert event["rows_returned"] == len(out["rows"])
    assert event["user_id"] == settings.principal.user_id
    assert event["role"] == settings.principal.role
    assert verify_chain(settings.audit_log) is None


def test_result_values_are_not_logged(service: GovernedQueryService, settings: Settings) -> None:
    out = call_ask(service, "visits by payer in 2024")
    assert out["rows"], "need a non-empty result for this test to mean anything"
    (event,) = read_events(settings.audit_log)
    assert not {"rows", "result", "columns", "values"} & event.keys()
    logged = settings.audit_log.read_text(encoding="utf-8")
    for payer, _count in out["rows"]:
        assert payer not in logged  # result values (here: payer names) never reach the log


def test_unmatched_question_is_denied_without_sql_and_still_audited(
    service: GovernedQueryService, settings: Settings
) -> None:
    out = call_ask(service, "Show me every patient's SSN")
    assert out["outcome"] == "denied"
    assert out["reason_code"] == "METRIC_NOT_FOUND"
    assert out["sql"] is None and out["rows"] == []
    assert set(out["candidates"]) == {"encounter_count", "patient_roster"}

    (event,) = read_events(settings.audit_log)
    assert event["outcome"] == "denied"
    assert event["generated_sql"] is None


def test_execution_failure_is_audited_with_its_sql(
    service: GovernedQueryService, settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    def boom(*_: object) -> None:
        raise RuntimeError("engine down")

    monkeypatch.setattr(service, "_run", boom)
    out = call_ask(service, "encounters per month in 2025")
    assert out["outcome"] == "error"
    assert out["reason_code"] == "INTERNAL_ERROR"
    assert out["rows"] == []
    assert "engine down" not in str(out)  # internals are not leaked to the agent

    (event,) = read_events(settings.audit_log)
    assert event["outcome"] == "error"
    assert event["generated_sql"] == out["sql"] is not None


def test_fails_closed_when_audit_cannot_be_written(
    service: GovernedQueryService, monkeypatch: pytest.MonkeyPatch
) -> None:
    def broken(_: dict[str, Any]) -> dict[str, Any]:
        raise OSError("disk full")

    monkeypatch.setattr(service.audit, "record", broken)
    out = call_ask(service, "How many encounters per month in 2025?")
    assert out["outcome"] == "error"
    assert out["reason_code"] == "AUDIT_UNAVAILABLE"
    assert out["rows"] == [] and out["sql"] is None
