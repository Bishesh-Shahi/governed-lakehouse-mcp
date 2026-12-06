"""Turn a plain-English question into a structured request, deterministically.

The resolver never produces SQL and never copies question text into anything that will. Its
only outputs are names chosen from the semantic layer, a grain from a fixed set, and an integer
year. It does not decide what is allowed; governance does that next. Language understanding
beyond this is the calling agent's job.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

from govlake.semantic import Dataset, Field_, Grain, Metric, SemanticLayer

MAX_QUESTION_CHARS = 2000

_GRAIN_PATTERNS: dict[Grain, re.Pattern[str]] = {
    "month": re.compile(r"\b(per|by|each|every) month\b|\bmonthly\b|\bmonth by month\b"),
    "year": re.compile(r"\b(per|by|each|every) year\b|\byearly\b|\bannual(ly)?\b"),
}
_YEAR = re.compile(r"\b(20[0-9]{2})\b")


@dataclass(frozen=True)
class Request:
    """A request for one metric or dataset; built by the resolver or by the structured tool."""

    target: str
    dimensions: tuple[str, ...] = ()
    columns: tuple[str, ...] = ()
    grain: Grain | None = None
    year: int | None = None


@dataclass(frozen=True)
class Unresolved:
    reason: str
    candidates: tuple[str, ...] = field(default=())


def _normalize(text: str) -> str:
    return " " + re.sub(r"[^a-z0-9]+", " ", text.lower()).strip() + " "


def _longest_match(normalized: str, phrases: tuple[str, ...]) -> int:
    """Length of the longest phrase found on word boundaries; 0 if none."""
    best = 0
    for phrase in phrases:
        p = _normalize(phrase)
        if p.strip() and p in normalized:
            best = max(best, len(p))
    return best


def _mentioned(text: str, fields: tuple[Field_, ...]) -> tuple[str, ...]:
    return tuple(
        f.name for f in fields if _longest_match(text, (f.name.replace("_", " "), *f.synonyms))
    )


def resolve(question: str, layer: SemanticLayer) -> Request | Unresolved:
    if not question.strip():
        return Unresolved("The question is empty.")
    if len(question) > MAX_QUESTION_CHARS:
        return Unresolved(f"The question is longer than {MAX_QUESTION_CHARS} characters.")

    text = _normalize(question)
    names = tuple(t.name for t in layer.targets)
    scored = sorted(
        ((_longest_match(text, (t.name.replace("_", " "), *t.synonyms)), t) for t in layer.targets),
        key=lambda pair: pair[0],
        reverse=True,
    )
    if not scored or scored[0][0] == 0:
        return Unresolved("Nothing defined matches the question.", names)
    if len(scored) > 1 and scored[0][0] == scored[1][0]:
        return Unresolved(
            "The question matches more than one definition equally.",
            tuple(t.name for score, t in scored if score == scored[0][0]),
        )
    target = scored[0][1]
    years = {int(y) for y in _YEAR.findall(text)}
    if len(years) > 1:
        return Unresolved("Ask about one year at a time.", (target.name,))
    year = years.pop() if years else None

    if isinstance(target, Dataset):
        if year is not None:
            return Unresolved(f"{target.name} cannot be filtered by year.", (target.name,))
        # Defaults plus anything the question names, in the dataset's own column order. A
        # forbidden column is kept here on purpose, so governance can deny and log the attempt.
        wanted = set(target.default_columns) | set(_mentioned(text, target.columns))
        columns = tuple(c.name for c in target.columns if c.name in wanted)
        return Request(target.name, columns=columns)

    metric: Metric = target
    grain = next(
        (g for g, pat in _GRAIN_PATTERNS.items() if pat.search(text) and g in metric.time.grains),
        None,
    )
    dimensions = _mentioned(text, metric.dimensions)
    return Request(metric.name, dimensions=dimensions, grain=grain, year=year)
