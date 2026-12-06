import json
from pathlib import Path

from govlake.audit import GENESIS, AuditLog, read_events, verify_chain


def test_events_are_chained_and_survive_restart(tmp_path: Path) -> None:
    path = tmp_path / "audit.jsonl"
    AuditLog(path).record({"n": 1})
    AuditLog(path).record({"n": 2})  # a new process continues the chain
    events = read_events(path)
    assert [e["n"] for e in events] == [1, 2]
    assert events[0]["prev_hash"] == GENESIS
    assert verify_chain(path) is None


def test_editing_a_past_event_breaks_the_chain(tmp_path: Path) -> None:
    path = tmp_path / "audit.jsonl"
    log = AuditLog(path)
    for n in range(3):
        log.record({"outcome": "denied", "n": n})
    lines = path.read_text(encoding="utf-8").splitlines()
    first = json.loads(lines[0])
    first["outcome"] = "allowed"
    lines[0] = json.dumps(first, sort_keys=True, separators=(",", ":"))
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    assert verify_chain(path) == 2


def test_deleting_a_middle_event_breaks_the_chain(tmp_path: Path) -> None:
    path = tmp_path / "audit.jsonl"
    log = AuditLog(path)
    for n in range(3):
        log.record({"n": n})
    lines = path.read_text(encoding="utf-8").splitlines()
    path.write_text("\n".join([lines[0], lines[2]]) + "\n", encoding="utf-8")
    assert verify_chain(path) == 2
