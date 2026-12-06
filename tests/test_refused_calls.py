"""Calls refused before governance runs (bad arguments, unknown tools), out-of-range input and
request floods must still be denied cleanly and audited."""

from __future__ import annotations

import asyncio
from typing import Any

import pytest
from mcp import Client

from govlake.audit import read_events, verify_chain
from govlake.governance import MAX_YEAR
from govlake.server import build_server
from govlake.service import GovernedQueryService

from .conftest import PRINCIPAL


def _call(svc: GovernedQueryService, tool: str, args: dict[str, Any]) -> Any:
    async def go() -> Any:
        async with Client(build_server(svc)) as client:
            return await client.call_tool(tool, args)

    return asyncio.run(go())


@pytest.mark.parametrize(
    ("tool", "args", "reason"),
    [
        ("query_metric", {"name": "encounter_count", "year": "2025 OR 1=1"}, "INVALID_REQUEST"),
        ("query_metric", {"name": "encounter_count", "grain": "week"}, "INVALID_REQUEST"),
        ("ask", {}, "INVALID_REQUEST"),
        ("drop_tables", {"confirm": True}, "UNKNOWN_TOOL"),
    ],
)
def test_refused_tool_calls_are_audited(
    service: GovernedQueryService, tool: str, args: dict[str, Any], reason: str
) -> None:
    result = _call(service, tool, args)
    assert result.is_error
    (event,) = read_events(service.settings.audit_log)
    assert (event["tool"], event["outcome"], event["reason_code"]) == (tool, "denied", reason)
    assert event["rows_returned"] == 0
    assert event["user_id"] == PRINCIPAL.user_id


def test_refused_call_arguments_are_truncated(service: GovernedQueryService) -> None:
    _call(service, "query_metric", {"name": "encounter_count", "year": "9" * 10_000})
    (event,) = read_events(service.settings.audit_log)
    assert len(event["request"]["arguments"]) <= 2000


@pytest.mark.parametrize("year", [-1, 0, MAX_YEAR + 1, 10**30])
def test_out_of_range_years_are_invalid_not_internal_errors(
    service: GovernedQueryService, year: int
) -> None:
    result = service.query("encounter_count", year=year)
    assert (result.outcome, result.reason_code) == ("denied", "INVALID_REQUEST")
    assert read_events(service.settings.audit_log)[-1]["reason_code"] == "INVALID_REQUEST"


def test_request_flood_is_fully_audited(service: GovernedQueryService) -> None:
    questions = ["How many encounters in 2025?", "list patients", "drop table patients"] * 40
    for q in questions:
        service.ask(q)
    events = read_events(service.settings.audit_log)
    assert len(events) == len(questions)
    assert verify_chain(service.settings.audit_log) is None
