"""Compile an authorized Plan into parameterized DuckDB SQL.

Every identifier comes from the validated semantic layer and policy; every value (year bounds,
row-filter values) is a bound parameter. The compiler applies the plan; it makes no decisions.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime

from govlake.governance import Output, Plan
from govlake.semantic import Metric

MAX_ROWS = 1000


@dataclass(frozen=True)
class CompiledQuery:
    sql: str
    params: tuple[object, ...]
    columns: tuple[str, ...]  # what the caller sees
    subjects_column: bool = False  # a trailing hidden COUNT(DISTINCT subject) for suppression


SUBJECTS = "__subjects"


def _q(identifier: str) -> str:
    return f'"{identifier}"'


def _output_expr(output: Output) -> str:
    """Mask inside SQL wherever possible, so the raw value never leaves DuckDB."""
    col = _q(output.column)
    match output.mask:
        case "none" | "pseudonymize":  # pseudonymize: keyed HMAC applied by the service
            return col
        case "initial":
            return f"left({col}, 1) || '.'"
        case "year":
            return f"CAST(year({col}) AS INTEGER)"
        case "zip3":
            return f"left({col}, 3) || '**'"
        case _:
            raise ValueError(f"mask {output.mask!r} cannot be output")


def compile_plan(plan: Plan) -> CompiledQuery:
    target = plan.target
    select: list[str] = []
    columns: list[str] = []
    where: list[str] = []
    params: list[object] = []

    if isinstance(target, Metric) and plan.grain:
        select.append(
            f"CAST(date_trunc('{plan.grain}', {_q(target.time.column)}) AS DATE) "
            f"AS {_q(plan.grain)}"
        )
        columns.append(plan.grain)
    for output in plan.outputs:
        select.append(f"{_output_expr(output)} AS {_q(output.name)}")
        columns.append(output.name)
    n_keys = len(select)

    if isinstance(target, Metric):
        m = target.measure
        measure_sql = "COUNT(*)" if m.agg == "count" else f"SUM({_q(m.column or '')})"
        select.append(f"{measure_sql} AS {_q(target.name)}")
        columns.append(target.name)
        select.append(f"COUNT(DISTINCT {_q(target.subject)}) AS {_q(SUBJECTS)}")
        if plan.year is not None:
            where.append(f"{_q(target.time.column)} >= ? AND {_q(target.time.column)} < ?")
            params += [datetime(plan.year, 1, 1), datetime(plan.year + 1, 1, 1)]

    if plan.row_filter:
        where.append(f"{_q(plan.row_filter.column)} = ?")
        params.append(plan.row_filter.value)

    # Identifiers are regex-validated names from YAML; values go in `params`, never here.
    sql = f"SELECT {', '.join(select)} FROM {_q(target.source)}"  # noqa: S608
    if where:
        sql += " WHERE " + " AND ".join(where)
    if isinstance(target, Metric) and n_keys:
        ordinals = ", ".join(str(i) for i in range(1, n_keys + 1))
        sql += f" GROUP BY {ordinals} ORDER BY {ordinals}"
    elif not isinstance(target, Metric):
        sql += " ORDER BY " + ", ".join(str(i) for i in range(1, len(select) + 1))
    sql += f" LIMIT {MAX_ROWS}"
    return CompiledQuery(
        sql=sql,
        params=tuple(params),
        columns=tuple(columns),
        subjects_column=isinstance(target, Metric),
    )
