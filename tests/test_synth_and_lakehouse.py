from pathlib import Path

import duckdb
import pytest

from govlake import lakehouse, synth
from govlake.config import Settings


def test_generation_is_deterministic() -> None:
    a, b = synth.generate(40, seed=1), synth.generate(40, seed=1)
    assert all(a[name].equals(b[name]) for name in a)
    assert not a["encounters"].equals(synth.generate(40, seed=2)["encounters"])


def test_synthetic_ssns_use_never_issued_area_number() -> None:
    ssns = synth.generate(40, seed=1)["patients"].column("ssn").to_pylist()
    assert ssns and all(s.startswith("999-") for s in ssns)


def test_tables_round_trip_through_iceberg(settings: Settings) -> None:
    assert lakehouse.is_seeded(settings, synth.generate(5, seed=1))
    encounters = lakehouse.read_table(settings, "encounters")
    assert encounters.num_rows > 0
    assert encounters.schema.names == synth.ENCOUNTERS_SCHEMA.names


def test_connection_is_locked_down(settings: Settings) -> None:
    con = lakehouse.connect(settings, ["encounters"])
    try:
        assert con.execute("SELECT COUNT(*) FROM encounters").fetchone() is not None
        for blocked in (
            "SELECT * FROM read_csv('pyproject.toml')",
            "COPY encounters TO 'leak.csv'",
            "INSTALL httpfs",
            "SET enable_external_access = true",
        ):
            with pytest.raises(duckdb.Error):
                con.execute(blocked)
    finally:
        con.close()
    assert not Path("leak.csv").exists()


def test_connect_rejects_unsafe_table_names(settings: Settings) -> None:
    with pytest.raises(ValueError, match="invalid table names"):
        lakehouse.connect(settings, ['encounters"; DROP TABLE x; --'])


def test_outdated_seed_is_detected(settings: Settings) -> None:
    current = synth.generate(5, seed=1)
    older = {**current, "patients": current["patients"].drop_columns(["organization"])}
    lakehouse.write_tables(settings, older)
    assert not lakehouse.is_seeded(settings, current)
    lakehouse.write_tables(settings, current)
    assert lakehouse.is_seeded(settings, current)
