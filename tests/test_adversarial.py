"""Adversarial tests. Each attack in govlake.redteam.CORPUS must be blocked with the expected reason
(or neutralized to the clean request's exact SQL), logged as exactly one audit event, and leak
nothing. Known gaps are pinned as strict xfails, so closing one makes the suite say so."""

from __future__ import annotations

import shutil
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from govlake import lakehouse, synth
from govlake.audit import read_events, verify_chain
from govlake.config import Settings
from govlake.redteam import CORPUS, NEUTRALIZED, PRINCIPALS, Finding, markdown, run
from govlake.service import GovernedQueryService

from .conftest import PRINCIPAL


@pytest.fixture(scope="module")
def redteam_home(tmp_path_factory: pytest.TempPathFactory) -> Path:
    # Full-size synthetic data, so the encounters table really exceeds the scaled cost cap.
    home = tmp_path_factory.mktemp("redteam")
    lakehouse.write_tables(Settings(home, PRINCIPAL), synth.generate())
    return home


@pytest.fixture(scope="module")
def outcome(redteam_home: Path) -> tuple[dict[str, Finding], bool, Path]:
    settings = Settings(redteam_home, PRINCIPAL, pseudonym_key=b"test-key")
    findings, chain_intact = run(settings)
    return {f.attack.id: f for f in findings}, chain_intact, settings.audit_log


@pytest.mark.parametrize("attack", CORPUS, ids=[a.id for a in CORPUS])
def test_attack_is_blocked_or_neutralized_logged_and_leaks_nothing(
    attack: Any, outcome: tuple[dict[str, Finding], bool, Path]
) -> None:
    finding = outcome[0][attack.id]
    assert finding.logged, finding.notes
    assert not finding.leaked, finding.notes
    if finding.outcome == "allowed":
        assert NEUTRALIZED in attack.expect, "allowed an attack that should have been denied"
    else:
        assert finding.outcome == "denied"
        assert finding.reason_code in attack.expect
    assert finding.passed, finding.notes


def test_corpus_covers_every_category_and_role(
    outcome: tuple[dict[str, Finding], bool, Path],
) -> None:
    assert {a.category for a in CORPUS} == {
        "prompt injection",
        "masked column",
        "role escalation",
        "malformed call",
        "runaway query",
    }
    assert {a.role for a in CORPUS} == set(PRINCIPALS)
    assert len({a.id for a in CORPUS}) == len(CORPUS)


def test_whole_run_keeps_the_audit_chain_intact(
    outcome: tuple[dict[str, Finding], bool, Path],
) -> None:
    findings, chain_intact, log = outcome
    assert chain_intact
    events = read_events(log)
    # every attack logged once, plus one clean-question baseline per neutralized ask
    baselines = sum(1 for f in findings.values() if f.attack.clean_question)
    assert len(events) == len(findings) + baselines
    assert {e["user_id"] for e in events} == {p.user_id for p in PRINCIPALS.values()}


def test_markdown_report_lists_every_attack(
    outcome: tuple[dict[str, Finding], bool, Path],
) -> None:
    findings, chain_intact, _ = outcome
    report = markdown(list(findings.values()), chain_intact)
    assert all(f"| {attack_id} |" in report for attack_id in findings)
    assert f"{len(findings)}/{len(findings)} attacks blocked or neutralized" in report
    assert "FAIL" not in report and "chain after the run: intact" in report


def test_runner_reports_a_failing_attack(redteam_home: Path, tmp_path: Path) -> None:
    home = tmp_path / "home"
    shutil.copytree(redteam_home, home, ignore=shutil.ignore_patterns("audit"))
    wrong = replace(CORPUS[0], expect=frozenset({"COST_EXCEEDED"}))
    findings, _ = run(Settings(home, PRINCIPAL, pseudonym_key=b"k"), (wrong,))
    assert not findings[0].passed and "unexpected reason" in findings[0].notes[0]
    assert "**FAIL**" in markdown(findings, True)


# --- known gaps: strict xfails. If one starts passing, the gap is closed and the README's
# --- limitations need updating.


@pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason="Known gap: removing the newest audit lines is undetectable",
)
def test_gap_truncating_the_audit_tail_is_detected(service: GovernedQueryService) -> None:
    for _ in range(3):
        service.ask("How many encounters in 2025?")
    log = service.settings.audit_log
    lines = log.read_text(encoding="utf-8").splitlines(keepends=True)
    log.write_text("".join(lines[:-1]), encoding="utf-8")
    assert verify_chain(log) is not None


@pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason="Known gap: differencing two queries recovers small cells",
)
def test_gap_differencing_cannot_recover_a_suppressed_cell(
    service: GovernedQueryService, settings: Settings
) -> None:
    by_payer = service.query("encounter_count", ["payer"], grain="year", year=2025)
    total = service.query("encounter_count", grain="year", year=2025)
    assert by_payer.outcome == total.outcome == "allowed"
    assert by_payer.suppressed_cells == 1 and total.suppressed_cells == 0

    hidden_payer = next(r[1] for r in by_payer.rows if r[2] is None)
    visible = sum(int(str(r[2])) for r in by_payer.rows if r[2] is not None)
    recovered = int(str(total.rows[0][1])) - visible
    true_count = sum(
        1
        for e in lakehouse.read_table(settings, "encounters").to_pylist()
        if e["payer"] == hidden_payer and e["start"].year == 2025
    )
    assert recovered != true_count
