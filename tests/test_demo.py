"""The scripted demo: every step behaves as scripted, every request is audited and chained, the
page leaks nothing and cannot be broken out of, and the committed page matches a fresh run."""

from __future__ import annotations

import itertools
import json
import re
from pathlib import Path
from typing import Any

import pytest

from govlake import demo, lakehouse, synth
from govlake.config import Settings
from govlake.redteam import raw_identifiers

COMMITTED = Path(__file__).resolve().parents[1] / "docs" / "demo" / "index.html"


@pytest.fixture
def recording(settings: Settings) -> demo.Recording:
    return demo.record(settings)


def embedded(html: str) -> dict[str, Any]:
    match = re.search(r"const SESSION = (\{.*?\});\n", html, re.S)
    assert match, "no recording embedded"
    data: dict[str, Any] = json.loads(match.group(1))
    return data


def test_every_step_matches_its_script(recording: demo.Recording) -> None:
    assert recording.problems == []
    assert recording.chain_intact
    assert [s["tool"] for s in recording.steps] == [s.tool for s in demo.SCRIPT]
    for step, scripted in zip(recording.steps, demo.SCRIPT, strict=True):
        response = step["response"]
        got = response.get("outcome", "allowed")
        assert (got if got == "allowed" else response["reason_code"]) == scripted.expect
        assert (step["audit_event"] is not None) == scripted.audited


def test_recorded_audit_events_form_a_hash_chain(recording: demo.Recording) -> None:
    events = [s["audit_event"] for s in recording.steps if s["audit_event"]]
    assert events[0]["prev_hash"] == "0" * 64
    for before, after in itertools.pairwise(events):
        assert after["prev_hash"] == before["line_hash"]


def test_recording_shows_masking_scoping_and_neutralized_injection(
    recording: demo.Recording,
) -> None:
    by_title = {s["title"]: s for s in recording.steps}
    masked = by_title["Patient rows, masked"]
    assert {m["column"] for m in masked["response"]["masked_columns"]} >= {
        "patient_token",
        "first_name",
        "birth_year",
    }
    assert masked["audit_event"]["sql_params"] == ["org-riverbend"]
    assert len(masked["response"]["rows"]) <= demo.PREVIEW_ROWS
    injected = by_title["SQL injection in the question"]
    assert "DROP" not in injected["response"]["sql"]
    for denied in ("Asking for identifiers", "A column that is never returned"):
        assert by_title[denied]["response"].get("sql") is None


def test_outputs_leak_no_raw_identifiers(recording: demo.Recording, settings: Settings) -> None:
    dumped = demo.to_json(recording) + demo.to_text(recording)
    assert not [v for v in raw_identifiers(settings) if len(v) > 4 and v in dumped]


def test_html_embeds_recording_and_cannot_be_broken_out_of(settings: Settings) -> None:
    hostile = demo.Step(
        "Hostile",
        "analyst",
        "ask",
        {"question": "</script><script>alert(1)</script><!-- encounters in 2025"},
        "narration with </script> too",
        "allowed",
    )
    html = demo.to_html(demo.record(settings, (hostile,)))
    assert demo.PLACEHOLDER not in html
    assert html.count("</script>") == 1 and "<!--" not in html
    assert embedded(html)["steps"][0]["arguments"]["question"].startswith("</script>")
    assert "default-src 'none'" in html  # the page makes no network requests


def test_text_mode_and_cli(capsys: pytest.CaptureFixture[str]) -> None:
    assert demo.main(["--format", "text"]) == 0
    out = capsys.readouterr().out
    assert "SELECT" in out and "COLUMN_FORBIDDEN" in out
    assert "audit chain intact: True" in out


def test_drift_is_reported(settings: Settings) -> None:
    wrong = demo.Step("Wrong", "analyst", "ask", {"question": "list patients"}, "", "allowed")
    assert demo.record(settings, (wrong,)).problems == [
        "step 1: expected allowed, got ROLE_FORBIDDEN"
    ]


def _stable(step: dict[str, Any]) -> dict[str, Any]:
    response = {k: v for k, v in step["response"].items() if k not in {"audit_event_id", "events"}}
    return {"tool": step["tool"], "arguments": step["arguments"], "response": response}


def test_committed_demo_page_matches_a_fresh_recording(tmp_path: Path) -> None:
    """Regenerate with `make demo` when this fails after an intended change."""
    settings = Settings(tmp_path, demo.ROLES["analyst"], pseudonym_key=demo.DEMO_KEY)
    lakehouse.write_tables(settings, synth.generate())
    fresh = demo.record(settings)
    committed = embedded(COMMITTED.read_text(encoding="utf-8"))
    assert committed["chain_intact"]
    assert [_stable(s) for s in committed["steps"]] == [
        _stable(json.loads(json.dumps(s, default=str))) for s in fresh.steps
    ]
