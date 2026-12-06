"""Layer 4: OpenTelemetry audit spans and the auditor's view of the audit log."""

from __future__ import annotations

import json
from collections.abc import Callable, Iterator
from dataclasses import replace

import pytest
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor, SpanExporter, SpanExportResult
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

from govlake import lakehouse, telemetry
from govlake.audit import read_events
from govlake.config import Principal, Settings
from govlake.service import GovernedQueryService, QueryResult

ANALYST = Principal("ana", "population_analyst")
COORDINATOR = Principal("cora", "care_coordinator", organization="org-riverbend")
AUDITOR = Principal("audrey", "auditor")


@pytest.fixture
def traced(settings: Settings) -> Iterator[tuple[GovernedQueryService, InMemorySpanExporter]]:
    exporter = InMemorySpanExporter()
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    svc = GovernedQueryService(settings, tracer_provider=provider)
    yield svc, exporter
    svc.close()


Call = Callable[[GovernedQueryService], QueryResult]
REQUESTS: list[tuple[str, Call]] = [
    ("allowed", lambda s: s.ask("encounters per month by payer in 2025", principal=COORDINATOR)),
    ("masked", lambda s: s.ask("list patients", principal=COORDINATOR)),
    ("denied", lambda s: s.ask("list patients", principal=ANALYST)),
    ("forbidden", lambda s: s.query("patient_roster", columns=["ssn"], principal=COORDINATOR)),
    ("unresolved", lambda s: s.ask("show me the SSNs", principal=ANALYST)),
]


@pytest.mark.parametrize(("label", "call"), REQUESTS, ids=[r[0] for r in REQUESTS])
def test_every_request_gets_one_span_that_matches_its_audit_event(
    traced: tuple[GovernedQueryService, InMemorySpanExporter],
    settings: Settings,
    label: str,
    call: Call,
) -> None:
    svc, exporter = traced
    out = call(svc)
    (span,) = exporter.get_finished_spans()
    (event,) = read_events(settings.audit_log)
    attrs = dict(span.attributes or {})

    assert event["trace_id"] == f"{span.context.trace_id:032x}"
    assert event["span_id"] == f"{span.context.span_id:016x}"
    assert attrs["govlake.audit_event_id"] == event["event_id"] == out.audit_event_id
    assert attrs["enduser.id"] == event["user_id"]
    assert attrs["govlake.role"] == event["role"]
    assert attrs["govlake.outcome"] == event["outcome"] == out.outcome
    assert attrs.get("govlake.reason_code") == event["reason_code"]
    assert attrs.get("db.query.text") == event["generated_sql"]
    assert list(attrs["govlake.masked_columns"]) == [  # type: ignore[arg-type]
        f"{m['column']}:{m['mask']}" for m in event["masked_columns"]
    ]
    assert attrs["govlake.policy_version"] == event["policy_version"]


def test_spans_carry_no_result_values_or_identifiers(
    traced: tuple[GovernedQueryService, InMemorySpanExporter], settings: Settings
) -> None:
    svc, exporter = traced
    keyed = GovernedQueryService(
        replace(settings, pseudonym_key=b"span-secret-key"),
        tracer_provider=svc._provider,
    )
    try:
        out = keyed.ask("list patients", principal=COORDINATOR)
    finally:
        keyed.close()
    dumped = " ".join(s.to_json() for s in exporter.get_finished_spans())
    assert "span-secret-key" not in dumped
    for row in out.rows:
        assert str(row[0]) not in dumped  # patient tokens are results; they stay out too
    patients = lakehouse.read_table(settings, "patients").to_pylist()
    for p in patients:
        for raw in (p["id"], p["ssn"], p["address"], p["birthdate"].isoformat()):
            assert raw not in dumped


def test_spans_are_written_to_a_file_never_stdout(
    settings: Settings, capsys: pytest.CaptureFixture[str]
) -> None:
    svc = GovernedQueryService(settings)  # default provider: JSONL exporter
    try:
        svc.ask("How many encounters in 2025?", principal=ANALYST)
    finally:
        svc.close()
    assert capsys.readouterr().out == ""  # stdout is the MCP channel in stdio mode
    lines = telemetry.spans_path(settings).read_text(encoding="utf-8").splitlines()
    span = json.loads(lines[-1])
    assert span["name"] == "govlake.ask"
    assert span["attributes"]["govlake.outcome"] == "allowed"


def test_broken_telemetry_does_not_block_answers_or_audit(settings: Settings) -> None:
    class Broken(SpanExporter):
        def export(self, spans: object) -> SpanExportResult:
            raise RuntimeError("collector down")

        def shutdown(self) -> None:
            return None

    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(Broken()))
    svc = GovernedQueryService(settings, tracer_provider=provider)
    try:
        out = svc.ask("How many encounters in 2025?", principal=ANALYST)
    finally:
        svc.close()
    assert out.outcome == "allowed"
    assert read_events(settings.audit_log)[-1]["event_id"] == out.audit_event_id


# --- the auditor --------------------------------------------------------------------------------


def test_auditor_reads_events_and_chain_status(service: GovernedQueryService) -> None:
    service.ask("How many encounters in 2025?", principal=ANALYST)
    service.ask("list patients", principal=ANALYST)
    out = service.read_audit(limit=10, principal=AUDITOR)
    assert out.outcome == "allowed"
    assert out.chain_intact is True
    assert [e["outcome"] for e in out.events] == ["allowed", "denied"]
    assert out.total_events == 2  # the read itself is logged after the snapshot


@pytest.mark.parametrize("who", [ANALYST, COORDINATOR, Principal("x", "admin")])
def test_other_roles_cannot_read_the_audit_log(
    service: GovernedQueryService, settings: Settings, who: Principal
) -> None:
    service.ask("How many encounters in 2025?", principal=ANALYST)
    out = service.read_audit(principal=who)
    assert (out.outcome, out.reason_code) == ("denied", "ROLE_FORBIDDEN")
    assert out.events == [] and out.chain_intact is None
    attempt = read_events(settings.audit_log)[-1]
    assert attempt["tool"] == "read_audit" and attempt["user_id"] == who.user_id


def test_auditor_sees_tampering(service: GovernedQueryService, settings: Settings) -> None:
    for _ in range(3):
        service.ask("How many encounters in 2025?", principal=ANALYST)
    lines = settings.audit_log.read_text(encoding="utf-8").splitlines()
    first = json.loads(lines[0])
    first["user_id"] = "someone-else"
    lines[0] = json.dumps(first, sort_keys=True, separators=(",", ":"))
    settings.audit_log.write_text("\n".join(lines) + "\n", encoding="utf-8")

    out = service.read_audit(principal=AUDITOR)
    assert out.chain_intact is False
    assert out.chain_broken_at_line == 2


def test_auditor_gets_no_data(service: GovernedQueryService) -> None:
    assert service.ask("How many encounters?", principal=AUDITOR).reason_code == "ROLE_FORBIDDEN"
