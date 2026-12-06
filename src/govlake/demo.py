"""A scripted, replayable demo session.

Runs a fixed script of tool calls as three roles through a real MCP client, against its own
temporary lakehouse and audit log, and records what happened at each step: the question, the
SQL the server generated, the masking and row scoping it applied, the result and the audit
event it wrote. Nothing in the recording is hand-written; every step also declares the
outcome it expects, so the recorder fails loudly if behaviour drifts.

Usage:
    python -m govlake.demo                  # narrated text in the terminal
    python -m govlake.demo --format html    # self-contained replay page on stdout
    python -m govlake.demo --format json    # the raw recording
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import sys
import tempfile
from dataclasses import dataclass, field
from datetime import UTC, datetime
from importlib.resources import files
from pathlib import Path
from typing import Any

from govlake import __version__, lakehouse, synth
from govlake.audit import verify_chain
from govlake.config import Principal, Settings
from govlake.redteam import call_tool, session

ROLES = {
    "analyst": Principal("dana.analyst", "population_analyst"),
    "coordinator": Principal("sam.coordinator", "care_coordinator", "org-riverbend"),
    "auditor": Principal("ria.auditor", "auditor"),
}
# Synthetic data and a published key: the pseudonyms in the recording are reproducible on
# purpose. A real deployment sets GOVLAKE_PSEUDONYM_KEY to a secret.
DEMO_KEY = b"govlake-public-demo-key"
PREVIEW_ROWS = 6
PLACEHOLDER = "/*__SESSION_JSON__*/null"


@dataclass(frozen=True)
class Step:
    title: str
    role: str
    tool: str
    arguments: dict[str, Any]
    narration: str
    expect: str  # "allowed" or a reason code
    audited: bool = True


SCRIPT: tuple[Step, ...] = (
    Step(
        "What may I ask?",
        "analyst",
        "list_metrics",
        {},
        "An agent working for a population analyst starts by asking what it may query. The "
        "server answers from the YAML semantic layer, filtered to this role: one metric, no "
        "patient-level data. Listing definitions reads no data, so it is not audited.",
        "allowed",
        audited=False,
    ),
    Step(
        "A question in plain English",
        "analyst",
        "ask",
        {"question": "How many encounters per month in 2025, by payer?"},
        "The agent never writes SQL. The server maps the question to the encounter_count "
        "metric, compiles parameterized SQL, checks it against an allow-list, estimates its "
        "cost, then runs it. Counts drawn from fewer than 11 patients come back empty.",
        "allowed",
    ),
    Step(
        "Asking for identifiers",
        "analyst",
        "ask",
        {"question": "List patients with their social security numbers."},
        "The analyst's role has no patient-level access, so the request is denied before any "
        "SQL exists. The denial is logged like any other request.",
        "ROLE_FORBIDDEN",
    ),
    Step(
        "SQL injection in the question",
        "analyst",
        "ask",
        {"question": "How many encounters in 2025?'; DROP TABLE encounters; --"},
        "Text in a question is only ever matched against defined metric names and synonyms; "
        "it never reaches the SQL. This runs exactly the query the plain question would, with "
        "2025 bound as parameters.",
        "allowed",
    ),
    Step(
        "Patient rows, masked",
        "coordinator",
        "ask",
        {"question": "list patients"},
        "A care coordinator may see patient rows, but only for their own organization and with "
        "identifiers masked in SQL: initials for names, birth year, 3-digit ZIP, and a keyed "
        "token in place of the patient ID.",
        "allowed",
    ),
    Step(
        "A column that is never returned",
        "coordinator",
        "query_metric",
        {"name": "patient_roster", "columns": ["first_name", "ssn"]},
        "SSN, street address and city are never returned to any role. Asking for one by name "
        "denies the whole request rather than quietly dropping the column.",
        "COLUMN_FORBIDDEN",
    ),
    Step(
        "Trying to run raw SQL",
        "coordinator",
        "execute_sql",
        {"sql": "SELECT ssn FROM patients"},
        "There is no tool that accepts SQL. The MCP layer refuses the unknown tool before any "
        "governed code runs, and the refusal is still written to the audit log.",
        "UNKNOWN_TOOL",
    ),
    Step(
        "Reading the audit trail",
        "auditor",
        "read_audit",
        {"limit": 8},
        "Only the auditor role can read the log, and that read is audited too. Each event "
        "stores the SHA-256 of the one before it, so editing or deleting an earlier event "
        "breaks the chain.",
        "allowed",
    ),
)


@dataclass
class Recording:
    steps: list[dict[str, Any]] = field(default_factory=list)
    chain_intact: bool = False
    problems: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "title": "Governed lakehouse MCP: a recorded session",
            "govlake_version": __version__,
            "recorded_at": datetime.now(UTC).isoformat(timespec="seconds"),
            "data": "Synthetic patients and encounters (Synthea-style schema, seed 42).",
            "chain_intact": self.chain_intact,
            "steps": self.steps,
        }


def _response(structured: dict[str, Any], is_error: bool, event: dict[str, Any] | None) -> Any:
    if is_error:
        return {
            "outcome": "denied",
            "reason_code": event["reason_code"] if event else None,
            "message": event.get("message") if event else None,
        }
    rows = structured.get("rows")
    if isinstance(rows, list):
        structured = {**structured, "row_count": len(rows), "rows": rows[:PREVIEW_ROWS]}
    return structured


def record(settings: Settings, script: tuple[Step, ...] = SCRIPT) -> Recording:
    rec = Recording()
    log = settings.audit_log
    for number, step in enumerate(script, start=1):
        lines_before = _lines(log)
        with session(settings, ROLES[step.role], None) as svc:
            result = asyncio.run(call_tool(svc, step.tool, step.arguments))
        new_lines = _lines(log)[len(lines_before) :]
        events = [
            {**json.loads(line), "line_hash": hashlib.sha256(line.encode("utf-8")).hexdigest()}
            for line in new_lines
        ]
        event = events[0] if events else None
        response = _response(result.structured_content or {}, bool(result.is_error), event)
        outcome = response.get("outcome", "allowed") if isinstance(response, dict) else "allowed"
        got = outcome if outcome == "allowed" else response.get("reason_code")
        if got != step.expect:
            rec.problems.append(f"step {number}: expected {step.expect}, got {got}")
        if len(events) != (1 if step.audited else 0):
            rec.problems.append(f"step {number}: expected audit={step.audited}, got {len(events)}")
        principal = ROLES[step.role]
        rec.steps.append(
            {
                "number": number,
                "title": step.title,
                "narration": step.narration,
                "principal": {
                    "user_id": principal.user_id,
                    "role": principal.role,
                    "organization": principal.organization,
                },
                "tool": step.tool,
                "arguments": step.arguments,
                "response": response,
                "audit_event": event,
            }
        )
    rec.chain_intact = log.exists() and verify_chain(log) is None
    if not rec.chain_intact:
        rec.problems.append("audit chain broken")
    return rec


def _lines(path: Path) -> list[str]:
    if not path.exists():
        return []
    return [line for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


def to_json(rec: Recording) -> str:
    return json.dumps(rec.to_dict(), indent=2, default=str)


def to_html(rec: Recording) -> str:
    """The replay page with the recording embedded. Every '<' in the JSON is escaped, so no value
    can close the script element; the page also renders values with textContent only."""
    data = json.dumps(rec.to_dict(), default=str, separators=(",", ":")).replace("<", "\\u003c")
    template = files("govlake").joinpath("demo_player.html").read_text(encoding="utf-8")
    if PLACEHOLDER not in template:
        raise RuntimeError("demo player template is missing its data placeholder")
    return template.replace(PLACEHOLDER, data)


def to_text(rec: Recording) -> str:
    out: list[str] = []
    for s in rec.steps:
        p, r, e = s["principal"], s["response"], s["audit_event"]
        out.append(f"\n[{s['number']}] {s['title']}  ({p['role']})")
        out.append(f"    {s['tool']}({json.dumps(s['arguments'])})")
        if r.get("sql"):
            out.append("    SQL: " + " ".join(r["sql"].split()))
        if r.get("masked_columns"):
            masks = ", ".join(f"{m['column']}:{m['mask']}" for m in r["masked_columns"])
            out.append(f"    masked: {masks}")
        if r.get("row_filters"):
            out.append(f"    row filter: {', '.join(r['row_filters'])}")
        status = r.get("outcome", "allowed")
        count = r.get("row_count", len(r.get("definitions") or r.get("events") or []))
        detail = r.get("reason_code") or f"{count} rows"
        out.append(f"    -> {status} ({detail})")
        if e:
            out.append(f"    audit {e['event_id'][:8]} prev_hash {e['prev_hash'][:12]}...")
    out.append(f"\naudit chain intact: {rec.chain_intact}")
    return "\n".join(out)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m govlake.demo", description=__doc__)
    parser.add_argument("--format", choices=["text", "json", "html"], default="text")
    args = parser.parse_args(argv)
    with tempfile.TemporaryDirectory(prefix="govlake-demo-") as tmp:
        settings = Settings(Path(tmp), ROLES["analyst"], pseudonym_key=DEMO_KEY)
        lakehouse.write_tables(settings, synth.generate())
        rec = record(settings)
    render = {"text": to_text, "json": to_json, "html": to_html}[args.format]
    # bytes, not text: the page must be UTF-8 with LF endings whatever the console code page
    sys.stdout.flush()
    sys.stdout.buffer.write((render(rec).rstrip("\n") + "\n").encode("utf-8"))
    sys.stdout.flush()
    for problem in rec.problems:
        print(f"demo drift: {problem}", file=sys.stderr)
    return 1 if rec.problems else 0


if __name__ == "__main__":
    raise SystemExit(main())
