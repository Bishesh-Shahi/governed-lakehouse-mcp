"""Runtime settings, read from environment variables."""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class Principal:
    """Who is asking. The demo takes it from config; real deployments need authentication."""

    user_id: str
    role: str
    organization: str | None = None


@dataclass(frozen=True)
class Settings:
    home: Path
    principal: Principal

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
        )
