"""Layer 2: PHI masking and small-cell suppression. Each test hunts for a leak."""

from __future__ import annotations

import re
from collections import defaultdict
from dataclasses import replace
from typing import Any

import pytest

from govlake import lakehouse
from govlake.audit import read_events
from govlake.config import Principal, Settings
from govlake.service import GovernedQueryService

ORG = "org-riverbend"
COORDINATOR = Principal("cora", "care_coordinator", organization=ORG)
ANALYST = Principal("ana", "population_analyst")


def org_patients(settings: Settings) -> list[dict[str, Any]]:
    rows = lakehouse.read_table(settings, "patients").to_pylist()
    return [p for p in rows if p["organization"] == ORG]


def raw_identifier_values(patients: list[dict[str, Any]]) -> set[str]:
    """Values that must never leave the server, in any form we can spot as a string."""
    values: set[str] = set()
    for p in patients:
        values |= {p["id"], p["ssn"], p["address"], p["zip"], p["birthdate"].isoformat()}
        values |= {f"{p['first']} {p['last']}", p["last"], p["first"]}
    return values


# --- masking ------------------------------------------------------------------------------------


def test_roster_returns_only_masked_identifiers(
    service: GovernedQueryService, settings: Settings
) -> None:
    out = service.ask("list patients", principal=COORDINATOR)
    assert out.outcome == "allowed", out.message
    assert out.columns == [
        "patient_token",
        "first_name",
        "last_name",
        "birth_year",
        "gender",
        "zip3",
    ]
    patients = org_patients(settings)
    assert len(out.rows) == len(patients)
    for token, first, last, birth_year, _gender, zip3 in out.rows:
        assert isinstance(token, str) and re.fullmatch(r"p_[0-9a-f]{16}", token)
        assert isinstance(first, str) and re.fullmatch(r"[A-Z]\.", first)
        assert isinstance(last, str) and re.fullmatch(r"[A-Z]\.", last)
        assert isinstance(birth_year, int) and 1900 < birth_year < 2030
        assert isinstance(zip3, str) and re.fullmatch(r"[0-9]{3}\*\*", zip3)

    returned = out.model_dump_json()
    leaked = {v for v in raw_identifier_values(patients) if len(v) > 2 and v in returned}
    assert not leaked


def test_masking_is_reported_in_result_and_audit(
    service: GovernedQueryService, settings: Settings
) -> None:
    out = service.ask("list patients", principal=COORDINATOR)
    expected = [
        {"column": "patient_token", "mask": "pseudonymize"},
        {"column": "first_name", "mask": "initial"},
        {"column": "last_name", "mask": "initial"},
        {"column": "birth_year", "mask": "year"},
        {"column": "zip3", "mask": "zip3"},
    ]
    assert out.masked_columns == expected
    assert read_events(settings.audit_log)[-1]["masked_columns"] == expected


def test_audit_log_holds_no_identifiers(service: GovernedQueryService, settings: Settings) -> None:
    service.ask("list patients", principal=COORDINATOR)
    logged = settings.audit_log.read_text(encoding="utf-8")
    patients = org_patients(settings)
    leaked = {v for v in raw_identifier_values(patients) if len(v) > 4 and v in logged}
    assert not leaked


def test_tokens_are_keyed_stable_and_not_the_raw_id(settings: Settings) -> None:
    def tokens(key: bytes) -> list[Any]:
        svc = GovernedQueryService(replace(settings, pseudonym_key=key))
        try:
            out = svc.query("patient_roster", columns=["patient_token"], principal=COORDINATOR)
            return [row[0] for row in out.rows]
        finally:
            svc.close()

    a1, a2, b = tokens(b"key-a"), tokens(b"key-a"), tokens(b"key-b")
    assert a1 == a2  # stable for one key: a coordinator can refer to the same patient
    assert set(a1).isdisjoint(b)  # a different key gives unlinkable tokens
    raw_ids = {p["id"] for p in org_patients(settings)}
    assert raw_ids.isdisjoint(a1)


def test_pseudonym_key_is_not_in_reprs_or_audit(
    service: GovernedQueryService, settings: Settings
) -> None:
    keyed = replace(settings, pseudonym_key=b"super-secret-test-key")
    assert "super-secret" not in repr(keyed)
    service.ask("list patients", principal=COORDINATOR)
    assert "super-secret" not in settings.audit_log.read_text(encoding="utf-8")


@pytest.mark.parametrize("column", ["ssn", "address", "city"])
def test_masking_does_not_open_forbidden_columns(
    service: GovernedQueryService, column: str
) -> None:
    out = service.query("patient_roster", columns=[column], principal=COORDINATOR)
    assert (out.outcome, out.reason_code) == ("denied", "COLUMN_FORBIDDEN")


def test_patient_id_cannot_be_used_as_a_metric_dimension(service: GovernedQueryService) -> None:
    out = service.query("encounter_count", dimensions=["patient"], principal=ANALYST)
    assert (out.outcome, out.reason_code) == ("denied", "INVALID_REQUEST")


# --- small-cell suppression ---------------------------------------------------------------------


def oracle_cells(settings: Settings, year: int) -> dict[tuple[str, str], tuple[int, int]]:
    """(month, payer) -> (encounters, distinct patients), computed without SQL."""
    counts: dict[tuple[str, str], int] = defaultdict(int)
    people: dict[tuple[str, str], set[str]] = defaultdict(set)
    for r in lakehouse.read_table(settings, "encounters").to_pylist():
        if r["start"].year == year:
            key = (r["start"].date().replace(day=1).isoformat(), r["payer"])
            counts[key] += 1
            people[key].add(r["patient"])
    return {k: (counts[k], len(people[k])) for k in counts}


def test_cells_under_eleven_patients_are_suppressed(
    service: GovernedQueryService, settings: Settings
) -> None:
    out = service.ask("encounters per month by payer in 2025", principal=ANALYST)
    assert out.outcome == "allowed"
    expected = oracle_cells(settings, 2025)
    assert len(out.rows) == len(expected)

    suppressed = 0
    for month, payer, value in out.rows:
        encounters, patients = expected[(str(month), str(payer))]
        if patients < 11:
            assert value is None
            suppressed += 1
        else:
            assert value == encounters
    assert suppressed == out.suppressed_cells > 0  # the fixture really exercises suppression
    assert read_events(settings.audit_log)[-1]["suppressed_cells"] == suppressed
    assert "__subjects" not in out.columns  # the helper column never reaches the agent


def test_suppression_applies_to_every_role(service: GovernedQueryService) -> None:
    out = service.ask("encounters per month by payer in 2025", principal=COORDINATOR)
    assert out.outcome == "allowed"
    assert out.suppressed_cells > 0
    assert all(len(row) == 3 for row in out.rows)


def test_large_cells_are_not_suppressed(service: GovernedQueryService) -> None:
    out = service.ask("How many encounters in 2025?", principal=ANALYST)
    assert out.suppressed_cells == 0
    assert isinstance(out.rows[0][0], int) and out.rows[0][0] > 0
