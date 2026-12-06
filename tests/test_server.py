"""Smoke tests: the server answers health in-process, and the CLI works."""

import asyncio
from pathlib import Path

import pytest
from mcp.types import CallToolResult

from govlake import __version__
from govlake.cli import main
from govlake.server import build_server
from govlake.service import GovernedQueryService


def test_health_tool_returns_ok_and_version(service: GovernedQueryService) -> None:
    result = asyncio.run(build_server(service).call_tool("health", {}))
    assert isinstance(result, CallToolResult)
    assert not result.is_error
    assert result.structured_content == {"status": "ok", "version": __version__}


def test_cli_version(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as exc:
        main(["--version"])
    assert exc.value.code == 0
    assert __version__ in capsys.readouterr().out


def test_cli_seed_is_idempotent_with_if_missing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("GOVLAKE_HOME", str(tmp_path))
    assert main(["seed", "--patients", "10"]) == 0
    assert "seeded" in capsys.readouterr().out
    assert main(["seed", "--patients", "10", "--if-missing"]) == 0
    assert "already seeded" in capsys.readouterr().out
