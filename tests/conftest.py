"""Shared fixtures: one seeded lakehouse per session, copied per test so audit logs don't mix."""

from __future__ import annotations

import shutil
from collections.abc import Iterator
from pathlib import Path

import pytest

from govlake import lakehouse, synth
from govlake.config import Principal, Settings
from govlake.service import GovernedQueryService

TEST_PATIENTS = 60
TEST_SEED = 7
PRINCIPAL = Principal(user_id="test-user", role="population_analyst")


@pytest.fixture(scope="session")
def seeded_home(tmp_path_factory: pytest.TempPathFactory) -> Path:
    home = tmp_path_factory.mktemp("seeded")
    lakehouse.write_tables(
        Settings(home, PRINCIPAL), synth.generate(n_patients=TEST_PATIENTS, seed=TEST_SEED)
    )
    return home


@pytest.fixture
def settings(seeded_home: Path, tmp_path: Path) -> Settings:
    home = tmp_path / "home"
    shutil.copytree(seeded_home, home)
    return Settings(home, PRINCIPAL)


@pytest.fixture
def service(settings: Settings) -> Iterator[GovernedQueryService]:
    svc = GovernedQueryService(settings)
    yield svc
    svc.close()
