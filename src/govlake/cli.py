"""Command-line entry point: `govlake serve`."""

from __future__ import annotations

import argparse
from collections.abc import Sequence

from mcp.server.transport_security import TransportSecuritySettings

from govlake import __version__
from govlake.server import build_server


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="govlake", description=__doc__)
    parser.add_argument("--version", action="version", version=f"govlake {__version__}")
    sub = parser.add_subparsers(dest="command", required=True)

    serve = sub.add_parser("serve", help="Run the MCP server.")
    serve.add_argument("--transport", choices=["stdio", "http"], default="stdio")
    serve.add_argument("--host", default="127.0.0.1")
    serve.add_argument("--port", type=int, default=8000)
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    server = build_server()
    if args.transport == "stdio":
        server.run("stdio")
    else:
        # The SDK turns DNS-rebinding protection off unless settings are passed; turn it on.
        security = TransportSecuritySettings(
            enable_dns_rebinding_protection=True,
            allowed_hosts=["localhost:*", "127.0.0.1:*"],
            allowed_origins=["http://localhost:*", "http://127.0.0.1:*"],
        )
        server.run(
            "streamable-http",
            host=args.host,
            port=args.port,
            transport_security=security,
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
