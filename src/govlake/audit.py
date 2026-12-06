"""Append-only, hash-chained JSONL audit log. One event per request, whatever the outcome.

Each event stores `prev_hash`, the SHA-256 of the previous line, so editing or deleting a past
line breaks the chain and `verify_chain` reports where. Result values are never logged.
"""

from __future__ import annotations

import hashlib
import json
import threading
import uuid
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

GENESIS = "0" * 64


def _hash(line: str) -> str:
    return hashlib.sha256(line.encode("utf-8")).hexdigest()


class AuditLog:
    def __init__(self, path: Path) -> None:
        self.path = path
        self._lock = threading.Lock()
        path.parent.mkdir(parents=True, exist_ok=True)
        self._last_hash = GENESIS
        if path.exists():
            last = ""
            with path.open(encoding="utf-8") as f:
                for line in f:
                    if line.strip():
                        last = line.rstrip("\n")
            if last:
                self._last_hash = _hash(last)

    def record(self, fields: dict[str, Any]) -> dict[str, Any]:
        """Write one event and return it. Raises if the write fails (callers fail closed)."""
        with self._lock:
            event = {
                "event_id": str(uuid.uuid4()),
                "timestamp": datetime.now(UTC).isoformat(timespec="milliseconds"),
                **fields,
                "prev_hash": self._last_hash,
            }
            line = json.dumps(event, sort_keys=True, separators=(",", ":"), default=str)
            with self.path.open("a", encoding="utf-8", newline="\n") as f:
                f.write(line + "\n")
                f.flush()
            self._last_hash = _hash(line)
            return event


def read_events(path: Path) -> list[dict[str, Any]]:
    with path.open(encoding="utf-8") as f:
        return [json.loads(line) for line in f if line.strip()]


def verify_chain(path: Path) -> int | None:
    """Return None if the chain is intact, else the 1-based line number where it breaks."""
    expected = GENESIS
    with path.open(encoding="utf-8") as f:
        for n, raw in enumerate(f, start=1):
            line = raw.rstrip("\n")
            if not line:
                continue
            if json.loads(line).get("prev_hash") != expected:
                return n
            expected = _hash(line)
    return None
