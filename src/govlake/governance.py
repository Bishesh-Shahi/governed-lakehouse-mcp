"""Authorization: decide, before any SQL exists, what a principal may get for a request.

`authorize` returns either a Plan (exactly what to select, how to mask it, which row filter to
inject) or a Denial with a stable reason code. Everything is deny-by-default: unknown roles,
unlisted targets, unclassified columns and missing principal attributes are all denials.
"""

from __future__ import annotations

from dataclasses import dataclass

from govlake.config import Principal
from govlake.policy import Mask, Policy
from govlake.resolver import Request
from govlake.semantic import Dataset, Field_, Grain, Metric, SemanticLayer, Target

MIN_YEAR, MAX_YEAR = 1900, 2100

# Masks that may leave the server in a dataset column. count_only and forbid never may.
OUTPUT_MASKS: frozenset[Mask] = frozenset({"none", "initial", "year", "zip3", "pseudonymize"})


@dataclass(frozen=True)
class Denial:
    reason_code: str
    message: str


@dataclass(frozen=True)
class Output:
    name: str
    column: str
    mask: Mask


@dataclass(frozen=True)
class RowFilter:
    column: str
    value: str


@dataclass(frozen=True)
class Plan:
    target: Target
    outputs: tuple[Output, ...]  # metric dimensions, or dataset columns
    grain: Grain | None
    year: int | None
    row_filter: RowFilter | None

    @property
    def masked(self) -> list[dict[str, str]]:
        return [{"column": o.name, "mask": o.mask} for o in self.outputs if o.mask != "none"]


def authorize(
    request: Request, principal: Principal, layer: SemanticLayer, policy: Policy
) -> Plan | Denial:
    role = policy.role(principal.role)
    if role is None:
        return Denial("ROLE_FORBIDDEN", f"Unknown role {principal.role!r}.")

    target = layer.get(request.target)
    if target is None:
        return Denial("METRIC_NOT_FOUND", f"No metric or dataset named {request.target!r}.")
    allowed = role.metrics if isinstance(target, Metric) else role.datasets
    if target.name not in allowed:
        return Denial("ROLE_FORBIDDEN", f"Role {principal.role!r} may not query {target.name!r}.")

    shape = _check_shape(request, target)
    if isinstance(shape, Denial):
        return shape

    outputs = tuple(
        Output(name, field.column, policy.rule(target.source, field.column).mask)
        for name, field in shape
    )
    forbidden = [o.name for o in outputs if not _output_allowed(o, target)]
    if forbidden:
        return Denial(
            "COLUMN_FORBIDDEN",
            f"Role {principal.role!r} may not see: {', '.join(forbidden)}.",
        )
    if isinstance(target, Metric):
        time_rule = policy.rule(target.source, target.time.column)
        subject_rule = policy.rule(target.source, target.subject)
        if time_rule.mask != "none" or subject_rule.mask not in ("count_only", "none"):
            return Denial("COLUMN_FORBIDDEN", f"{target.name} uses a column the policy forbids.")

    row_filter = None
    if role.row_filter:
        value = getattr(principal, role.row_filter.principal_attribute)
        column_rule = policy.rule(target.source, role.row_filter.column)
        if not value:
            return Denial(
                "ROLE_FORBIDDEN",
                f"Role {principal.role!r} needs a {role.row_filter.principal_attribute}.",
            )
        if column_rule.mask == "forbid":  # cannot scope this source: fail closed
            return Denial("ROLE_FORBIDDEN", f"{target.name} cannot be row-scoped for this role.")
        row_filter = RowFilter(role.row_filter.column, value)

    return Plan(target, outputs, request.grain, request.year, row_filter)


def _output_allowed(output: Output, target: Target) -> bool:
    if isinstance(target, Metric):
        return output.mask == "none"  # grouping by a masked value is not supported
    return output.mask in OUTPUT_MASKS


def _check_shape(request: Request, target: Target) -> list[tuple[str, Field_]] | Denial:
    """Validate the request against the definition; return (output name, field) pairs."""
    if request.year is not None and not MIN_YEAR <= request.year <= MAX_YEAR:
        return Denial("INVALID_REQUEST", f"year must be between {MIN_YEAR} and {MAX_YEAR}.")
    if isinstance(target, Metric):
        if request.columns:
            return Denial("INVALID_REQUEST", "Metrics take dimensions, not columns.")
        if request.grain and request.grain not in target.time.grains:
            return Denial("INVALID_REQUEST", f"{target.name} has no {request.grain} grain.")
        pairs: list[tuple[str, Field_]] = []
        for name in request.dimensions:
            dim = target.dimension(name)
            if dim is None:
                return Denial("INVALID_REQUEST", f"{target.name} has no dimension {name!r}.")
            pairs.append((name, dim))
        if len(set(request.dimensions)) != len(request.dimensions):
            return Denial("INVALID_REQUEST", "Duplicate dimensions.")
        return pairs

    dataset: Dataset = target
    if request.dimensions or request.grain or request.year is not None:
        return Denial("INVALID_REQUEST", "Datasets take columns only.")
    names = request.columns or dataset.default_columns
    pairs = []
    for name in names:
        col = dataset.column(name)
        if col is None:
            return Denial("INVALID_REQUEST", f"{dataset.name} has no column {name!r}.")
        pairs.append((name, col))
    if len(set(names)) != len(names):
        return Denial("INVALID_REQUEST", "Duplicate columns.")
    return pairs
