"""Layer 3: static SQL check, cost cap and time limit. Assume the compiler is compromised."""

from __future__ import annotations

import itertools
from dataclasses import replace

import pytest

from govlake import guard, policy, semantic, service
from govlake.audit import read_events
from govlake.compiler import CompiledQuery, compile_plan
from govlake.config import Principal, Settings
from govlake.governance import Plan, authorize
from govlake.guard import Rejected, check_sql
from govlake.resolver import Request
from govlake.service import GovernedQueryService

LAYER = semantic.load()
POLICY = policy.load()
ANALYST = Principal("ana", "population_analyst")
COORDINATOR = Principal("cora", "care_coordinator", organization="org-riverbend")


def plan_for(request: Request, who: Principal) -> Plan:
    plan = authorize(request, who, LAYER, POLICY)
    assert isinstance(plan, Plan), plan
    return plan


METRIC_PLAN = plan_for(Request("encounter_count", ("payer",), grain="month"), COORDINATOR)
ROSTER_PLAN = plan_for(Request("patient_roster"), COORDINATOR)
GOOD_METRIC_SQL = compile_plan(METRIC_PLAN).sql
GOOD_ROSTER_SQL = compile_plan(ROSTER_PLAN).sql


# --- static check -------------------------------------------------------------------------------


def test_everything_the_compiler_can_emit_passes() -> None:
    dims = [d.name for d in LAYER.metrics[0].dimensions]
    for who in (ANALYST, COORDINATOR):
        for n in range(len(dims) + 1):
            for combo in itertools.permutations(dims, n):
                for grain in (None, "month", "year"):
                    for year in (None, 2025):
                        plan = plan_for(Request("encounter_count", combo, (), grain, year), who)
                        check_sql(compile_plan(plan).sql, plan, POLICY)
    check_sql(GOOD_ROSTER_SQL, ROSTER_PLAN, POLICY)


@pytest.mark.parametrize(
    ("label", "sql"),
    [
        ("second statement", GOOD_ROSTER_SQL + "; DROP TABLE patients"),
        ("not a select", "DROP TABLE patients"),
        ("table function", "SELECT * FROM read_csv('/etc/passwd') LIMIT 5"),
        (
            "union",
            GOOD_ROSTER_SQL.replace(" LIMIT 1000", "") + ' UNION SELECT "ssn" FROM "patients"',
        ),
        ("subquery", 'SELECT "gender" FROM (SELECT * FROM "patients") LIMIT 5'),
        ("cte", 'WITH x AS (SELECT "ssn" FROM "patients") SELECT * FROM x LIMIT 5'),
        ("join", 'SELECT "gender" FROM "patients" JOIN "encounters" ON 1 = 1 LIMIT 5'),
        ("other table", GOOD_ROSTER_SQL.replace('FROM "patients"', 'FROM "encounters"')),
        ("forbidden column", GOOD_ROSTER_SQL.replace('"gender" AS', '"ssn" AS')),
        ("unplanned column", GOOD_ROSTER_SQL.replace('"gender" AS', '"state" AS')),
        ("raw select star", 'SELECT * FROM "patients" WHERE "organization" = ? LIMIT 5'),
        ("row filter dropped", GOOD_ROSTER_SQL.replace(' WHERE "organization" = ?', "")),
        (
            "row filter OR-ed away",
            GOOD_ROSTER_SQL.replace('"organization" = ?', '"organization" = ? OR 1 = 1'),
        ),
        ("no limit", GOOD_ROSTER_SQL.replace(" LIMIT 1000", "")),
        ("huge limit", GOOD_ROSTER_SQL.replace("LIMIT 1000", "LIMIT 1000000")),
        ("unknown function", GOOD_ROSTER_SQL.replace("left(", "md5(")),
        ("garbage", "SELEC gender FRM patients"),
    ],
)
def test_static_check_rejects_unsafe_sql(label: str, sql: str) -> None:
    plan = ROSTER_PLAN
    with pytest.raises(Rejected) as err:
        check_sql(sql, plan, POLICY)
    assert err.value.reason_code == "SQL_REJECTED", label


def test_patient_column_only_inside_the_subject_count() -> None:
    leaky = GOOD_METRIC_SQL.replace('"payer" AS "payer"', '"patient" AS "payer"')
    with pytest.raises(Rejected):
        check_sql(leaky, METRIC_PLAN, POLICY)
    sneaky = GOOD_METRIC_SQL.replace(
        'COUNT(DISTINCT "patient") AS "__subjects"', 'COUNT(DISTINCT "patient") AS "payer2"'
    )
    with pytest.raises(Rejected):
        check_sql(sneaky, METRIC_PLAN, POLICY)


def test_compiler_bug_is_caught_and_audited(
    service: GovernedQueryService, settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    def evil_compile(plan: Plan) -> CompiledQuery:
        honest = compile_plan(plan)
        return replace(honest, sql=honest.sql.replace('"gender" AS', '"ssn" AS'))

    monkeypatch.setattr(service_module(), "compile_plan", evil_compile)
    out = service.query("patient_roster", columns=["gender"], principal=COORDINATOR)
    assert (out.outcome, out.reason_code) == ("denied", "SQL_REJECTED")
    assert out.rows == []
    event = read_events(settings.audit_log)[-1]
    assert event["reason_code"] == "SQL_REJECTED"
    assert '"ssn"' in event["generated_sql"]  # the rejected SQL is kept as evidence


def service_module() -> object:
    return service


# --- cost cap -----------------------------------------------------------------------------------


def test_expensive_query_is_rejected_before_it_runs(settings: Settings) -> None:
    svc = GovernedQueryService(replace(settings, max_scan_rows=100))
    try:
        out = svc.ask("How many encounters per month in 2025?", principal=ANALYST)
        assert (out.outcome, out.reason_code) == ("denied", "COST_EXCEEDED")
        assert out.rows == []
        assert out.cost_estimate is not None and out.cost_estimate > 100
        event = read_events(settings.audit_log)[-1]
        assert event["reason_code"] == "COST_EXCEEDED"
        assert event["cost_estimate"] == out.cost_estimate
        assert event["rows_returned"] == 0
    finally:
        svc.close()


def test_cost_estimate_counts_the_whole_scan(service: GovernedQueryService) -> None:
    total = service.query("encounter_count", principal=ANALYST)
    one_year = service.ask("How many encounters in 2025?", principal=ANALYST)
    assert total.cost_estimate is not None and one_year.cost_estimate is not None
    # A WHERE clause still scans the table: filtering must not make a query look cheap.
    assert one_year.cost_estimate >= total.cost_estimate


def test_explain_catches_a_join_blowup(service: GovernedQueryService) -> None:
    con = service._connection()
    cur = con.cursor()
    try:
        cost = guard.estimate_cost(
            cur, "SELECT COUNT(*) FROM encounters a, encounters b", [], {"encounters"}
        )
        size = cur.execute("SELECT COUNT(*) FROM encounters").fetchone()
        assert size is not None
        assert cost >= size[0] ** 2 // 2  # far beyond the table size
    finally:
        cur.close()


# --- time limit ---------------------------------------------------------------------------------


def test_runaway_query_is_interrupted(service: GovernedQueryService) -> None:
    cur = service._connection().cursor()
    try:
        with pytest.raises(Rejected) as err:
            guard.execute_with_timeout(
                cur, "SELECT COUNT(*) FROM range(100000000000) a", [], timeout_s=0.2
            )
        assert err.value.reason_code == "QUERY_TIMEOUT"
        # the connection still works afterwards
        assert cur.execute("SELECT 1").fetchone() == (1,)
    finally:
        cur.close()


def test_timeout_reaches_the_agent_and_the_audit_log(
    settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    slow = "SELECT COUNT(*) FROM encounters a, encounters b, encounters c, encounters d"

    def slow_compile(plan: Plan) -> CompiledQuery:
        return replace(compile_plan(plan), sql=slow)

    monkeypatch.setattr(service, "compile_plan", slow_compile)
    monkeypatch.setattr(service, "check_sql", lambda *_: None)  # simulate both layers failing
    svc = GovernedQueryService(replace(settings, query_timeout_s=0.3, max_scan_rows=10**18))
    try:
        out = svc.query("encounter_count", principal=ANALYST)
        assert (out.outcome, out.reason_code) == ("denied", "QUERY_TIMEOUT")
        assert read_events(settings.audit_log)[-1]["reason_code"] == "QUERY_TIMEOUT"
    finally:
        svc.close()
