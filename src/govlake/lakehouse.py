"""Iceberg storage (PyIceberg + SQLite catalog) and a locked-down DuckDB view of it."""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping

import duckdb
import pyarrow as pa
from pyiceberg.catalog.sql import SqlCatalog

from govlake.config import Settings

NAMESPACE = "raw"
_TABLE_NAME = re.compile(r"^[a-z_][a-z0-9_]{0,62}$")


def catalog(settings: Settings) -> SqlCatalog:
    settings.warehouse.mkdir(parents=True, exist_ok=True)
    return SqlCatalog(
        "govlake",
        uri=f"sqlite:///{settings.catalog_db.as_posix()}",
        # A plain path, not a file:// URI: PyIceberg mangles Windows file URIs ("/C:/...").
        warehouse=settings.warehouse.as_posix(),
    )


# Each helper closes its catalog: an open SQLAlchemy pool keeps catalog.db locked on Windows.


def write_tables(settings: Settings, tables: dict[str, pa.Table]) -> None:
    """Create or replace each table in the `raw` namespace."""
    with catalog(settings) as cat:
        cat.create_namespace_if_not_exists(NAMESPACE)
        for name, data in tables.items():
            ident = f"{NAMESPACE}.{name}"
            if cat.table_exists(ident):
                cat.drop_table(ident)
            cat.create_table(ident, schema=data.schema).append(data)


def is_seeded(settings: Settings, tables: Mapping[str, pa.Table]) -> bool:
    """True if every table exists with the same column names as `tables`.

    Comparing columns (not just existence) means data seeded by an older version is rebuilt.
    """
    if not settings.catalog_db.exists():
        return False
    with catalog(settings) as cat:
        for name, data in tables.items():
            ident = f"{NAMESPACE}.{name}"
            if not cat.table_exists(ident):
                return False
            stored = [f.name for f in cat.load_table(ident).schema().fields]
            if stored != list(data.schema.names):
                return False
    return True


def read_table(settings: Settings, name: str) -> pa.Table:
    with catalog(settings) as cat:
        return cat.load_table(f"{NAMESPACE}.{name}").scan().to_arrow()


def connect(settings: Settings, tables: Iterable[str]) -> duckdb.DuckDBPyConnection:
    """In-memory DuckDB with the given Iceberg tables registered, then locked.

    After locking, SQL cannot read files or URLs, install extensions, export data, or change
    settings: the registered tables are the only data it can reach.
    """
    names = list(tables)
    if bad := [n for n in names if not _TABLE_NAME.match(n)]:
        raise ValueError(f"invalid table names: {bad}")
    con = duckdb.connect(":memory:")
    for name in names:
        # Copy into DuckDB storage: a registered Arrow view is visible only to this connection,
        # not to the per-query cursors. Names were validated above.
        staging = f"_stage_{name}"
        con.register(staging, read_table(settings, name))
        con.execute(f'CREATE TABLE "{name}" AS SELECT * FROM "{staging}"')  # noqa: S608
        con.unregister(staging)
    con.execute("SET enable_external_access = false")
    con.execute("SET autoinstall_known_extensions = false")
    con.execute("SET autoload_known_extensions = false")
    con.execute("SET lock_configuration = true")
    return con
