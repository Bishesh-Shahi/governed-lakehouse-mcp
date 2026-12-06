"""Command-line entry point: `govlake seed`, `govlake serve`."""

from __future__ import annotations

import argparse
from collections.abc import Sequence

from mcp.server.transport_security import TransportSecuritySettings

from govlake import __version__, lakehouse, synth
from govlake.config import Settings
from govlake.server import build_server


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="govlake", description=__doc__)
    parser.add_argument("--version", action="version", version=f"govlake {__version__}")
    sub = parser.add_subparsers(dest="command", required=True)

    seed = sub.add_parser("seed", help="Write synthetic Synthea-schema data as Iceberg tables.")
    seed.add_argument("--patients", type=int, default=500)
    seed.add_argument("--seed", type=int, default=42)
    seed.add_argument("--if-missing", action="store_true", help="Do nothing if already seeded.")

    serve = sub.add_parser("serve", help="Run the MCP server.")
    serve.add_argument("--transport", choices=["stdio", "http"], default="stdio")
    serve.add_argument("--host", default="127.0.0.1")
    serve.add_argument("--port", type=int, default=8000)
    return parser


def _seed(settings: Settings, patients: int, seed: int, if_missing: bool) -> None:
    tables = synth.generate(n_patients=patients, seed=seed)
    if if_missing and lakehouse.is_seeded(settings, tables):
        print(f"already seeded: {settings.home}")
        return
    lakehouse.write_tables(settings, tables)
    counts = ", ".join(f"{name}={t.num_rows}" for name, t in tables.items())
    print(f"seeded {settings.home}: {counts}")


def main(argv: Sequence[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    settings = Settings.from_env()
    if args.command == "seed":
        _seed(settings, args.patients, args.seed, args.if_missing)
        return 0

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
