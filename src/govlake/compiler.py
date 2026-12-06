"""Compile a MetricRequest into parameterized DuckDB SQL from its metric definition.

Every identifier comes from the validated semantic layer; every value is a bound parameter.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime

from govlake.resolver import MetricRequest
from govlake.semantic import Metric

MAX_ROWS = 1000


@dataclass(frozen=True)
class CompiledQuery:
    sql: str
    params: tuple[object, ...]
    columns: tuple[str, ...]


def _q(identifier: str) -> str:
    return f'"{identifier}"'


def compile_request(request: MetricRequest, metric: Metric) -> CompiledQuery:
    if request.metric != metric.name:
        raise ValueError("request does not match metric")

    select: list[str] = []
    columns: list[str] = []
    if request.grain:
        select.append(
            f"CAST(date_trunc('{request.grain}', {_q(metric.time.column)}) AS DATE) "
            f"AS {_q(request.grain)}"
        )
        columns.append(request.grain)
    for name in request.dimensions:
        select.append(f"{_q(metric.dimension(name).column)} AS {_q(name)}")
        columns.append(name)
    group_by = list(range(1, len(select) + 1))

    m = metric.measure
    measure_sql = "COUNT(*)" if m.agg == "count" else f"SUM({_q(m.column or '')})"
    select.append(f"{measure_sql} AS {_q(metric.name)}")
    columns.append(metric.name)

    # Identifiers are regex-validated semantic-layer names; values go in `params`, never here.
    sql = f"SELECT {', '.join(select)} FROM {_q(metric.source)}"  # noqa: S608
    params: list[object] = []
    if request.year is not None:
        sql += f" WHERE {_q(metric.time.column)} >= ? AND {_q(metric.time.column)} < ?"
        params += [datetime(request.year, 1, 1), datetime(request.year + 1, 1, 1)]
    if group_by:
        ordinals = ", ".join(map(str, group_by))
        sql += f" GROUP BY {ordinals} ORDER BY {ordinals}"
    sql += f" LIMIT {MAX_ROWS}"
    return CompiledQuery(sql=sql, params=tuple(params), columns=tuple(columns))
