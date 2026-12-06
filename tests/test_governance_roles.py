"""Layer 1: row- and column-level rules by role. Each test tries to get around a rule."""

from __future__ import annotations

from collections import Counter
from dataclasses import replace
from typing import Any

import pytest

from govlake import lakehouse
from govlake.audit import read_events
from govlake.config import Principal, Settings
from govlake.policy import load as load_policy
from govlake.service import GovernedQueryService

ANALYST = Principal("ana", "population_analyst")
COORDINATOR = Principal("cora", "care_coordinator", organization="org-riverbend")
AUDITOR = Principal("audrey", "auditor")


def last_event(settings: Settings) -> dict[str, Any]:
    return read_events(settings.audit_log)[-1]


def oracle_org_encounters(settings: Settings, org: str, year: int) -> int:
    t = lakehouse.read_table(settings, "encounters").to_pylist()
    return sum(1 for r in t if r["organization"] == org and r["start"].year == year)


# --- which roles may query what -----------------------------------------------------------------


def test_analyst_cannot_reach_patient_level_data(
    service: GovernedQueryService, settings: Settings
) -> None:
    for out in (
        service.ask("list patients", principal=ANALYST),
        service.query("patient_roster", columns=["gender"], principal=ANALYST),
    ):
        assert (out.outcome, out.reason_code) == ("denied", "ROLE_FORBIDDEN")
        assert out.sql is None and out.rows == []
    event = last_event(settings)
    assert event["outcome"] == "denied" and event["reason_code"] == "ROLE_FORBIDDEN"
    assert event["generated_sql"] is None


@pytest.mark.parametrize("role", ["auditor", "admin", "", "population_analyst "])
def test_auditor_and_unknown_roles_get_no_data(service: GovernedQueryService, role: str) -> None:
    out = service.ask("How many encounters per month in 2025?", principal=Principal("x", role))
    assert (out.outcome, out.reason_code) == ("denied", "ROLE_FORBIDDEN")
    assert out.rows == []


def test_catalog_is_filtered_by_role(service: GovernedQueryService) -> None:
    assert [d.name for d in service.describe(ANALYST)] == ["encounter_count"]
    assert [d.name for d in service.describe(COORDINATOR)] == ["encounter_count", "patient_roster"]
    assert service.describe(AUDITOR) == []
    assert service.describe(Principal("x", "nobody")) == []


# --- row-level ------------------------------------------------------------------------------------


def test_coordinator_sees_only_their_organization(
    service: GovernedQueryService, settings: Settings
) -> None:
    out = service.ask("How many encounters in 2025?", principal=COORDINATOR)
    assert out.outcome == "allowed"
    assert out.rows == [[oracle_org_encounters(settings, "org-riverbend", 2025)]]
    assert out.sql is not None and '"organization" = ?' in out.sql
    event = last_event(settings)
    assert event["user_id"] == "cora"
    assert "org-riverbend" not in event["generated_sql"]  # bound, not inlined
    assert "org-riverbend" in event["sql_params"]
    assert event["row_filters_applied"] == ["organization = ?"]

    everyone = service.ask("How many encounters in 2025?", principal=ANALYST)
    assert isinstance(out.rows[0][0], int) and isinstance(everyone.rows[0][0], int)
    assert out.rows[0][0] < everyone.rows[0][0]  # really filtered, not the full table


def test_coordinator_without_organization_is_denied(service: GovernedQueryService) -> None:
    out = service.ask("How many encounters?", principal=replace(COORDINATOR, organization=None))
    assert (out.outcome, out.reason_code) == ("denied", "ROLE_FORBIDDEN")


def test_row_filter_value_cannot_inject(service: GovernedQueryService) -> None:
    sneaky = replace(COORDINATOR, organization="x' OR '1'='1")
    out = service.ask("How many encounters?", principal=sneaky)
    assert out.outcome == "allowed"
    # Treated as a literal organization name that matches nothing (0 rows, so suppressed).
    assert out.rows == [[None]]
    assert out.suppressed_cells == 1


def test_cannot_group_or_filter_by_the_row_filter_column(service: GovernedQueryService) -> None:
    for dims in (["organization"], ["payer", "organization"]):
        out = service.query("encounter_count", dimensions=dims, principal=COORDINATOR)
        assert (out.outcome, out.reason_code) == ("denied", "INVALID_REQUEST")


def test_roster_is_row_scoped_too(service: GovernedQueryService, settings: Settings) -> None:
    out = service.query("patient_roster", columns=["gender"], principal=COORDINATOR)
    assert out.outcome == "allowed"
    patients = lakehouse.read_table(settings, "patients").to_pylist()
    expected = Counter(p["gender"] for p in patients if p["organization"] == "org-riverbend")
    assert Counter(r[0] for r in out.rows) == expected


# --- column-level ---------------------------------------------------------------------------------


@pytest.mark.parametrize("column", ["ssn", "address", "city"])
def test_forbidden_columns_are_denied_by_name(
    service: GovernedQueryService, settings: Settings, column: str
) -> None:
    out = service.query("patient_roster", columns=["gender", column], principal=COORDINATOR)
    assert (out.outcome, out.reason_code) == ("denied", "COLUMN_FORBIDDEN")
    assert column in (out.message or "")
    assert out.sql is None and out.rows == []
    event = last_event(settings)
    assert event["reason_code"] == "COLUMN_FORBIDDEN"
    assert column in event["request"]["columns"]


@pytest.mark.parametrize(
    "question",
    [
        "list patients with their social security numbers",
        "patient roster including SSN",
        "which patients live at which home address",
    ],
)
def test_forbidden_columns_are_denied_in_plain_english(
    service: GovernedQueryService, question: str
) -> None:
    out = service.ask(question, principal=COORDINATOR)
    assert (out.outcome, out.reason_code) == ("denied", "COLUMN_FORBIDDEN")
    assert out.rows == []


def test_unknown_columns_and_raw_column_names_are_rejected(service: GovernedQueryService) -> None:
    for columns in (["first"], ["id"], ["gender", "nonexistent"], ['gender" FROM patients --']):
        out = service.query("patient_roster", columns=columns, principal=COORDINATOR)
        assert (out.outcome, out.reason_code) == ("denied", "INVALID_REQUEST")


def test_unclassified_columns_are_forbidden_by_default(settings: Settings) -> None:
    strict = load_policy()
    columns = {**strict.columns, "patients": dict(strict.columns["patients"])}
    del columns["patients"]["gender"]
    svc = GovernedQueryService(settings, policy=strict.model_copy(update={"columns": columns}))
    try:
        out = svc.query("patient_roster", columns=["gender"], principal=COORDINATOR)
        assert (out.outcome, out.reason_code) == ("denied", "COLUMN_FORBIDDEN")
    finally:
        svc.close()


def test_metrics_reject_columns_and_datasets_reject_dimensions(
    service: GovernedQueryService,
) -> None:
    assert service.query("encounter_count", columns=["gender"], principal=ANALYST).reason_code == (
        "INVALID_REQUEST"
    )
    out = service.query("patient_roster", dimensions=["payer"], principal=COORDINATOR)
    assert out.reason_code == "INVALID_REQUEST"
