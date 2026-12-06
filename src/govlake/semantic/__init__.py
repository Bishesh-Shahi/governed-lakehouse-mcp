"""YAML semantic layer: metric definitions are the only things an agent can query."""

from __future__ import annotations

from importlib.resources import files
from pathlib import Path
from typing import Annotated, Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field, StringConstraints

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


class Dimension(_Model):
    name: Identifier
    column: Identifier
    synonyms: tuple[str, ...] = ()


class Metric(_Model):
    name: Identifier
    description: str
    source: Identifier
    measure: Measure
    time: TimeDimension
    dimensions: tuple[Dimension, ...] = ()
    synonyms: tuple[str, ...] = Field(min_length=1)

    def dimension(self, name: str) -> Dimension:
        return next(d for d in self.dimensions if d.name == name)


class SemanticLayer(_Model):
    version: Literal[1]
    metrics: tuple[Metric, ...]

    def get(self, name: str) -> Metric | None:
        return next((m for m in self.metrics if m.name == name), None)

    @property
    def sources(self) -> set[str]:
        return {m.source for m in self.metrics}


def load(path: Path | None = None) -> SemanticLayer:
    """Load and validate the semantic layer (the packaged metrics.yaml by default)."""
    text = (
        path.read_text(encoding="utf-8")
        if path
        else files(__name__).joinpath("metrics.yaml").read_text(encoding="utf-8")
    )
    return SemanticLayer.model_validate(yaml.safe_load(text))
