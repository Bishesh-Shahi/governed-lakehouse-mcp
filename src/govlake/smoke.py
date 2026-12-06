"""End-to-end smoke check against a running HTTP server.

Usage: python -m govlake.smoke [URL]

1. A real MCP client calls the `health` tool and expects status "ok".
2. A request with a forged Host header must be rejected (DNS-rebinding protection).
Exits non-zero on any failure.
"""

from __future__ import annotations

import asyncio
import sys
import urllib.error
import urllib.request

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
    check_forged_host_rejected(url)
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
