"""YAML semantic layer: metric and dataset definitions are the only things an agent can query."""

from __future__ import annotations

from importlib.resources import files
from pathlib import Path
from typing import Annotated, Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator

# Anything that becomes a SQL identifier must match this. It rules out quoting tricks even if
# someone edits the YAML carelessly.
Identifier = Annotated[str, StringConstraints(pattern=r"^[a-z_][a-z0-9_]{0,62}$")]
Grain = Literal["month", "year"]


class _Model(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class Measure(_Model):
    agg: Literal["count", "sum"]
    column: Identifier | None = None


class TimeDimension(_Model):
    column: Identifier
    grains: tuple[Grain, ...]


class Field_(_Model):
    """A named output (dimension or dataset column) backed by one source column."""

    name: Identifier
    column: Identifier
    synonyms: tuple[str, ...] = ()


class Metric(_Model):
    kind: Literal["metric"] = "metric"
    name: Identifier
    description: str
    source: Identifier
    subject: Identifier
    measure: Measure
    time: TimeDimension
    dimensions: tuple[Field_, ...] = ()
    synonyms: tuple[str, ...] = Field(min_length=1)

    def dimension(self, name: str) -> Field_ | None:
        return next((d for d in self.dimensions if d.name == name), None)


class Dataset(_Model):
    kind: Literal["dataset"] = "dataset"
    name: Identifier
    description: str
    source: Identifier
    columns: tuple[Field_, ...] = Field(min_length=1)
    default_columns: tuple[Identifier, ...] = Field(min_length=1)
    synonyms: tuple[str, ...] = Field(min_length=1)

    def column(self, name: str) -> Field_ | None:
        return next((c for c in self.columns if c.name == name), None)

    @model_validator(mode="after")
    def _defaults_exist(self) -> Dataset:
        missing = [c for c in self.default_columns if self.column(c) is None]
        if missing:
            raise ValueError(f"default_columns not defined: {missing}")
        return self


Target = Metric | Dataset


class SemanticLayer(_Model):
    version: Literal[1]
    metrics: tuple[Metric, ...]
    datasets: tuple[Dataset, ...] = ()

    @property
    def targets(self) -> tuple[Target, ...]:
        return (*self.metrics, *self.datasets)

    def get(self, name: str) -> Target | None:
        return next((t for t in self.targets if t.name == name), None)

    @property
    def sources(self) -> set[str]:
        return {t.source for t in self.targets}

    @model_validator(mode="after")
    def _unique_names(self) -> SemanticLayer:
        names = [t.name for t in self.targets]
        if len(names) != len(set(names)):
            raise ValueError("metric and dataset names must be unique")
        return self


def read_packaged(filename: str) -> str:
    return files(__name__).joinpath(filename).read_text(encoding="utf-8")


def load(path: Path | None = None) -> SemanticLayer:
    """Load and validate the semantic layer (the packaged metrics.yaml by default)."""
    text = path.read_text(encoding="utf-8") if path else read_packaged("metrics.yaml")
    return SemanticLayer.model_validate(yaml.safe_load(text))
