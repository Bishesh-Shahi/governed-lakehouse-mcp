"""Runtime settings, read from environment variables."""

from __future__ import annotations

import logging
import os
import secrets
from dataclasses import dataclass, field
from pathlib import Path

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class Principal:
    """Who is asking. The demo takes it from config; real deployments need authentication."""

    user_id: str
    role: str
    organization: str | None = None


def _pseudonym_key() -> bytes:
    key = os.environ.get("GOVLAKE_PSEUDONYM_KEY", "")
    if key:
        return key.encode("utf-8")
    log.warning("GOVLAKE_PSEUDONYM_KEY is not set: using a random key; tokens change on restart")
    return secrets.token_bytes(32)


@dataclass(frozen=True)
class Settings:
    home: Path
    principal: Principal
    # Key for patient tokens. Never logged, never put in SQL. repr=False keeps it out of reprs.
    pseudonym_key: bytes = field(default_factory=lambda: secrets.token_bytes(32), repr=False)
    max_scan_rows: int = 10_000_000  # cost cap: estimated rows a query may touch
    query_timeout_s: float = 5.0

    @property
    def warehouse(self) -> Path:
        return self.home / "warehouse"

    @property
    def catalog_db(self) -> Path:
        return self.home / "catalog.db"

    @property
    def audit_log(self) -> Path:
        return self.home / "audit" / "audit.jsonl"

    @classmethod
    def from_env(cls) -> Settings:
        return cls(
            home=Path(os.environ.get("GOVLAKE_HOME", "data")).resolve(),
            principal=Principal(
                user_id=os.environ.get("GOVLAKE_USER", "demo-user"),
                role=os.environ.get("GOVLAKE_ROLE", "population_analyst"),
                organization=os.environ.get("GOVLAKE_ORG") or None,
            ),
            pseudonym_key=_pseudonym_key(),
            max_scan_rows=int(os.environ.get("GOVLAKE_MAX_SCAN_ROWS", "10000000")),
            query_timeout_s=float(os.environ.get("GOVLAKE_QUERY_TIMEOUT_S", "5")),
        )
