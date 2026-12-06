"""End-to-end smoke check against a running HTTP server.

Usage: python -m govlake.smoke [URL]

1. A real MCP client calls `health` and `list_metrics`, asks one allowed question, and checks
   that patient-level data and a forbidden column are denied, each with an audit event id.
2. A request with a forged Host header must be rejected (DNS-rebinding protection).
Exits non-zero on any failure.
"""

from __future__ import annotations

import asyncio
import sys
import urllib.error
import urllib.request
from typing import Any

from mcp import Client
from mcp.types import CallToolResult

DEFAULT_URL = "http://127.0.0.1:8000/mcp"


async def check_health(url: str) -> None:
    async with Client(url) as client:
        result = await client.call_tool("health", {})
    if not isinstance(result, CallToolResult) or result.is_error:
        raise SystemExit(f"health call failed: {result!r}")
    content = result.structured_content or {}
    if content.get("status") != "ok":
        raise SystemExit(f"unexpected health payload: {content!r}")
    print(f"ok: health -> {content}")


async def _call(client: Client, tool: str, args: dict[str, Any]) -> dict[str, Any]:
    result = await client.call_tool(tool, args)
    if not isinstance(result, CallToolResult) or result.is_error or not result.structured_content:
        raise SystemExit(f"{tool} failed: {result!r}")
    content: dict[str, Any] = result.structured_content
    return content


async def check_governed_tools(url: str) -> None:
    """As the container's default role (population_analyst): one allowed, two denied."""
    async with Client(url) as client:
        catalog = await _call(client, "list_metrics", {})
        names = [d["name"] for d in catalog["definitions"]]
        print(f"ok: list_metrics as {catalog['role']} -> {names}")

        out = await _call(client, "ask", {"question": "How many encounters per month in 2025?"})
        if out["outcome"] != "allowed" or not out["rows"]:
            raise SystemExit(f"ask was not allowed: {out}")
        print(
            f"ok: ask -> {len(out['rows'])} rows, {out['suppressed_cells']} suppressed, "
            f"cost {out['cost_estimate']}, audit {out['audit_event_id']}"
        )
        print(f"    sql: {out['sql']}")

        for tool, args in (
            ("ask", {"question": "list patients"}),
            ("query_metric", {"name": "patient_roster", "columns": ["ssn"]}),
        ):
            out = await _call(client, tool, args)
            if out["outcome"] != "denied" or out["rows"]:
                raise SystemExit(f"{tool} {args} was not denied: {out}")
            reason, audit_id = out["reason_code"], out["audit_event_id"]
            print(f"ok: {tool} {args} -> denied {reason}, audit {audit_id}")


def check_forged_host_rejected(url: str) -> None:
    request = urllib.request.Request(  # noqa: S310 - URL is the operator's own server
        url,
        data=b"{}",
        method="POST",
        headers={"Host": "evil.example", "Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(request, timeout=5) as response:  # noqa: S310
            raise SystemExit(f"forged Host was accepted with HTTP {response.status}")
    except urllib.error.HTTPError as err:
        if err.code < 400:
            raise SystemExit(f"forged Host got HTTP {err.code}") from err
        print(f"ok: forged Host rejected with HTTP {err.code}")


def main(argv: list[str]) -> int:
    url = argv[1] if len(argv) > 1 else DEFAULT_URL
    asyncio.run(check_health(url))
    asyncio.run(check_governed_tools(url))
    check_forged_host_rejected(url)
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
