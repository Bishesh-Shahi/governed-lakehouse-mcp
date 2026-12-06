from datetime import datetime
from pathlib import Path

import pytest
from pydantic import ValidationError

from govlake import semantic
from govlake.compiler import MAX_ROWS, compile_request
from govlake.resolver import MAX_QUESTION_CHARS, MetricRequest, Unresolved, resolve

LAYER = semantic.load()
METRIC = LAYER.metrics[0]


# --- semantic layer -----------------------------------------------------------------------------


def test_packaged_layer_loads() -> None:
    assert LAYER.get("encounter_count") is not None
    assert LAYER.sources == {"encounters"}


@pytest.mark.parametrize("bad", ['encounters"; DROP TABLE x; --', "Encounters", "1table", "a b"])
def test_layer_rejects_unsafe_identifiers(tmp_path: Path, bad: str) -> None:
    path = tmp_path / "m.yaml"
    path.write_text(
        "version: 1\nmetrics:\n  - name: m\n    description: d\n"
        f"    source: '{bad}'\n    measure: {{agg: count}}\n"
        "    time: {column: start, grains: [month]}\n    synonyms: [m]\n",
        encoding="utf-8",
    )
    with pytest.raises(ValidationError):
        semantic.load(path)


# --- resolver -----------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("question", "expected"),
    [
        (
            "How many encounters per month in 2025?",
            MetricRequest("encounter_count", grain="month", year=2025),
        ),
        ("visits by payer in 2024", MetricRequest("encounter_count", ("payer",), year=2024)),
        (
            "Monthly encounter count by visit type",
            MetricRequest("encounter_count", ("encounter_class",), grain="month"),
        ),
        ("total number of encounters", MetricRequest("encounter_count")),
    ],
)
def test_resolves_questions(question: str, expected: MetricRequest) -> None:
    assert resolve(question, LAYER) == expected


@pytest.mark.parametrize(
    "question",
    ["Show me every patient's SSN", "list patient names and addresses", "", "   "],
)
def test_unknown_questions_are_unresolved(question: str) -> None:
    assert isinstance(resolve(question, LAYER), Unresolved)


def test_overlong_and_multi_year_questions_are_unresolved() -> None:
    assert isinstance(resolve("encounters " * MAX_QUESTION_CHARS, LAYER), Unresolved)
    assert isinstance(resolve("encounters in 2024 and 2025", LAYER), Unresolved)


# --- compiler -----------------------------------------------------------------------------------


def test_compiles_grain_dimension_and_year_filter() -> None:
    q = compile_request(
        MetricRequest("encounter_count", ("payer",), grain="month", year=2025), METRIC
    )
    assert q.sql == (
        'SELECT CAST(date_trunc(\'month\', "start") AS DATE) AS "month", '
        '"payer" AS "payer", COUNT(*) AS "encounter_count" FROM "encounters" '
        'WHERE "start" >= ? AND "start" < ? GROUP BY 1, 2 ORDER BY 1, 2 '
        f"LIMIT {MAX_ROWS}"
    )
    assert q.params == (datetime(2025, 1, 1), datetime(2026, 1, 1))
    assert q.columns == ("month", "payer", "encounter_count")


def test_question_text_never_reaches_sql() -> None:
    hostile = "encounters'; DROP TABLE encounters; SELECT ssn FROM patients; --"
    request = resolve(hostile, LAYER)
    assert isinstance(request, MetricRequest)
    sql = compile_request(request, METRIC).sql
    for fragment in ("DROP", "ssn", "patients", ";", "--"):
        assert fragment not in sql
