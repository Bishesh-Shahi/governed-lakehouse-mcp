"""Governance policy: roles, column classification and masking rules (policy.yaml)."""

from __future__ import annotations

import hashlib
from pathlib import Path
from typing import Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field

from govlake.semantic import Identifier, read_packaged

Mask = Literal["none", "initial", "year", "zip3", "pseudonymize", "count_only", "forbid"]
ColumnClass = Literal["identifier", "direct_identifier", "quasi_identifier", "attribute"]


class _Model(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class ColumnRule(_Model):
    class_: ColumnClass = Field(alias="class")
    mask: Mask = "forbid"


class RowFilter(_Model):
    column: Identifier
    principal_attribute: Literal["organization"]


class Role(_Model):
    metrics: tuple[Identifier, ...] = ()
    datasets: tuple[Identifier, ...] = ()
    row_filter: RowFilter | None = None
    audit_log: bool = False


class Policy(_Model):
    version: Literal[1]
    min_cell_size: int = Field(ge=1)
    columns: dict[Identifier, dict[Identifier, ColumnRule]]
    roles: dict[Identifier, Role]
    # sha256 of the policy and semantic-layer text, recorded on every audit event.
    fingerprint: str = ""

    def rule(self, table: str, column: str) -> ColumnRule:
        """Unclassified columns are forbidden: deny by default."""
        return self.columns.get(table, {}).get(column) or ColumnRule.model_validate(
            {"class": "identifier", "mask": "forbid"}
        )

    def role(self, name: str) -> Role | None:
        return self.roles.get(name)


def load(path: Path | None = None, semantic_text: str | None = None) -> Policy:
    text = path.read_text(encoding="utf-8") if path else read_packaged("policy.yaml")
    semantic = semantic_text if semantic_text is not None else read_packaged("metrics.yaml")
    digest = hashlib.sha256((text + "\n---\n" + semantic).encode("utf-8")).hexdigest()
    data = yaml.safe_load(text)
    return Policy.model_validate({**data, "fingerprint": digest[:16]})
