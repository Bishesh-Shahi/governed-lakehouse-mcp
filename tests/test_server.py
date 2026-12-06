"""Smoke tests: the server builds, lists its tools, and answers a tool call in-process."""

import asyncio

import pytest
from mcp.types import CallToolResult

from govlake import __version__
from govlake.cli import main
from govlake.server import build_server


def test_health_tool_is_listed() -> None:
    tools = asyncio.run(build_server().list_tools())
    assert [t.name for t in tools] == ["health"]


def test_health_tool_returns_ok_and_version() -> None:
    result = asyncio.run(build_server().call_tool("health", {}))
    assert isinstance(result, CallToolResult)
    assert not result.is_error
    assert result.structured_content == {"status": "ok", "version": __version__}


def test_cli_version(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as exc:
        main(["--version"])
    assert exc.value.code == 0
    assert __version__ in capsys.readouterr().out
