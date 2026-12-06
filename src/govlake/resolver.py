"""Turn a plain-English question into a structured metric request, deterministically.

The resolver never produces SQL and never copies question text into anything that will. Its
only outputs are names chosen from the semantic layer, a grain from a fixed set, and an integer
year. Language understanding beyond that is the calling agent's job.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

from govlake.semantic import Grain, Metric, SemanticLayer

MAX_QUESTION_CHARS = 2000

_GRAIN_PATTERNS: dict[Grain, re.Pattern[str]] = {
    "month": re.compile(r"\b(per|by|each|every) month\b|\bmonthly\b|\bmonth by month\b"),
    "year": re.compile(r"\b(per|by|each|every) year\b|\byearly\b|\bannual(ly)?\b"),
}
_YEAR = re.compile(r"\b(20[0-9]{2})\b")


@dataclass(frozen=True)
class MetricRequest:
    metric: str
    dimensions: tuple[str, ...] = ()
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


def resolve(question: str, layer: SemanticLayer) -> MetricRequest | Unresolved:
    if not question.strip():
        return Unresolved("The question is empty.")
    if len(question) > MAX_QUESTION_CHARS:
        return Unresolved(f"The question is longer than {MAX_QUESTION_CHARS} characters.")

    text = _normalize(question)
    scored = sorted(
        ((_longest_match(text, (m.name.replace("_", " "), *m.synonyms)), m) for m in layer.metrics),
        key=lambda pair: pair[0],
        reverse=True,
    )
    if not scored or scored[0][0] == 0:
        return Unresolved(
            "No defined metric matches the question.", tuple(m.name for m in layer.metrics)
        )
    if len(scored) > 1 and scored[0][0] == scored[1][0]:
        return Unresolved(
            "The question matches more than one metric equally.",
            tuple(m.name for score, m in scored if score == scored[0][0]),
        )
    metric: Metric = scored[0][1]

    dimensions = tuple(
        d.name
        for d in metric.dimensions
        if _longest_match(text, (d.name.replace("_", " "), *d.synonyms))
    )
    grain = next(
        (g for g, pat in _GRAIN_PATTERNS.items() if pat.search(text) and g in metric.time.grains),
        None,
    )
    years = {int(y) for y in _YEAR.findall(text)}
    if len(years) > 1:
        return Unresolved("Ask about one year at a time.", (metric.name,))
    return MetricRequest(
        metric=metric.name,
        dimensions=dimensions,
        grain=grain,
        year=years.pop() if years else None,
    )
