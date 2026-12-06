"""Last line of defence before DuckDB: a static check, a cost estimate and a time limit.

The compiler should never emit anything unsafe. These checks assume it might (a bug, a bad
YAML edit) and re-verify the SQL independently against the plan and the policy:

* static check: re-parse with sqlglot; one SELECT built only from an allow-list of AST node
  types, on the plan's one table, touching only columns the plan needs, with the row filter
  present and a LIMIT within bounds
* cost cap: reject before execution if estimated rows exceed the cap
* time limit: interrupt a query that runs too long
"""

from __future__ import annotations

import json
import math
import threading
from typing import Any

import duckdb
import sqlglot
from sqlglot import exp

from govlake.compiler import MAX_ROWS, SUBJECTS
from govlake.governance import Plan
from govlake.policy import Policy
from govlake.semantic import Metric


class Rejected(Exception):
    def __init__(self, reason_code: str, message: str) -> None:
        super().__init__(message)
        self.reason_code = reason_code
        self.message = message


# Every AST node type the compiler can produce. Anything else (joins, subqueries, CTEs, set
# operations, DDL/DML, table functions like read_csv, unknown functions) is rejected.
ALLOWED_NODES: frozenset[type[exp.Expression]] = frozenset(
    {
        exp.Select, exp.From, exp.Table, exp.Where, exp.Group, exp.Order, exp.Ordered,
        exp.Limit, exp.Alias, exp.Identifier, exp.Column, exp.Literal, exp.Placeholder,
        exp.Var, exp.DataType, exp.Star, exp.Distinct,
        exp.And, exp.EQ, exp.GTE, exp.LT,
        exp.Count, exp.Sum, exp.Cast, exp.TimestampTrunc, exp.Year, exp.Left, exp.DPipe,
    }
)  # fmt: skip


def check_sql(sql: str, plan: Plan, policy: Policy) -> None:
    """Raise Rejected("SQL_REJECTED", ...) unless `sql` is exactly what this plan permits."""

    def reject(why: str) -> Rejected:
        return Rejected("SQL_REJECTED", f"Generated SQL failed the static check: {why}.")

    try:
        statements = sqlglot.parse(sql, dialect="duckdb")
    except sqlglot.errors.ParseError as err:
        raise reject("unparseable") from err
    if len(statements) != 1 or not isinstance(statements[0], exp.Select):
        raise reject("not exactly one SELECT")
    select = statements[0]

    if bad := sorted({type(n).__name__ for n in select.walk() if type(n) not in ALLOWED_NODES}):
        raise reject(f"disallowed constructs {bad}")

    source = plan.target.source
    if {t.name for t in select.find_all(exp.Table)} != {source}:
        raise reject("wrong table")

    allowed = _allowed_columns(plan)
    for column in select.find_all(exp.Column):
        name = column.name
        if name not in allowed:
            raise reject(f"column {name!r} is not part of this plan")
        mask = policy.rule(source, name).mask
        if mask == "forbid":
            raise reject(f"column {name!r} is forbidden")
        if mask == "count_only" and not _inside_count_distinct(column):
            raise reject(f"column {name!r} may only be counted")
    for star in select.find_all(exp.Star):
        if not isinstance(star.parent, exp.Count):
            raise reject("SELECT *")

    if plan.row_filter and not _has_row_filter(select, plan.row_filter.column):
        raise reject("row filter missing")

    limit = select.args.get("limit")
    limit_value = limit.expression if isinstance(limit, exp.Limit) else None
    if not isinstance(limit_value, exp.Literal) or not 0 < int(limit_value.this) <= MAX_ROWS:
        raise reject("LIMIT missing or too large")


def _allowed_columns(plan: Plan) -> set[str]:
    columns = {o.column for o in plan.outputs}
    target = plan.target
    if isinstance(target, Metric):
        columns |= {target.time.column, target.subject}
        if target.measure.column:
            columns.add(target.measure.column)
    if plan.row_filter:
        columns.add(plan.row_filter.column)
    return columns


def _inside_count_distinct(node: exp.Expression) -> bool:
    parent = node.parent
    return (
        isinstance(parent, exp.Distinct)
        and isinstance(parent.parent, exp.Count)
        and isinstance(parent.parent.parent, exp.Alias)
        and parent.parent.parent.alias == SUBJECTS
    )


def _has_row_filter(select: exp.Select, column: str) -> bool:
    where = select.args.get("where")
    if where is None:
        return False
    # The filter must be a top-level conjunct, `column = ?`, so nothing can OR around it.
    conjuncts = list(where.this.flatten()) if isinstance(where.this, exp.And) else [where.this]
    return any(
        isinstance(c, exp.EQ)
        and isinstance(c.left, exp.Column)
        and c.left.name == column
        and isinstance(c.right, exp.Placeholder)
        for c in conjuncts
    )


def estimate_cost(
    cursor: duckdb.DuckDBPyConnection, sql: str, params: list[object], tables: set[str]
) -> int:
    """Rows the query would touch: the larger of the tables' sizes and any plan node's estimate.

    Table sizes count every row a scan reads (filters don't make the scan free); EXPLAIN's
    cardinalities catch intermediate blow-ups such as joins.
    """
    sizes = cursor.execute(
        "SELECT coalesce(sum(estimated_size), 0) FROM duckdb_tables() "
        "WHERE table_name IN (SELECT unnest(?::VARCHAR[]))",
        [sorted(tables)],
    ).fetchone()
    scanned = int(sizes[0]) if sizes else 0
    # `sql` has already passed check_sql; EXPLAIN plans it without running it.
    plan_rows = cursor.execute(f"EXPLAIN (FORMAT JSON) {sql}", params).fetchall()
    peak = max((_max_cardinality(n) for n in json.loads(plan_rows[0][1])), default=0)
    return max(scanned, peak)


def _max_cardinality(node: dict[str, Any]) -> int:
    """Largest row count anywhere in the plan, deriving estimates DuckDB leaves out.

    DuckDB omits cardinality on some operators (CROSS_PRODUCT reports none, and an aggregate
    above it reports 1), so a plain max would miss join blow-ups. A join without an estimate
    counts as the product of its inputs (the worst case); any other node as its largest child.
    """
    peak = 0

    def rows(n: dict[str, Any]) -> int:
        nonlocal peak
        children = [rows(c) for c in n.get("children", [])]
        info = n.get("extra_info")
        raw = (
            str(info.get("Estimated Cardinality", "")).lstrip("~") if isinstance(info, dict) else ""
        )
        name = str(n.get("name", ""))
        if raw.isdigit():
            own = int(raw)
        elif children and ("JOIN" in name or "CROSS_PRODUCT" in name):
            own = math.prod(children)
        else:
            own = max(children, default=0)
        peak = max(peak, own, *children)
        return own

    rows(node)
    return peak


def execute_with_timeout(
    cursor: duckdb.DuckDBPyConnection, sql: str, params: list[object], timeout_s: float
) -> list[tuple[Any, ...]]:
    """Run the query; interrupt it and raise Rejected("QUERY_TIMEOUT") after timeout_s."""
    timer = threading.Timer(timeout_s, cursor.interrupt)
    timer.start()
    try:
        return cursor.execute(sql, params).fetchall()
    except duckdb.InterruptException as err:
        raise Rejected("QUERY_TIMEOUT", f"Query exceeded {timeout_s:g}s and was stopped.") from err
    finally:
        timer.cancel()
