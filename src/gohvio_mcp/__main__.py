"""gohvio-lumi-mcp: run the server over stdio, or set up an installation.

    gohvio-lumi-mcp init --home ~/gohvio-acme --id acme --name "Acme Inc"
    gohvio-lumi-mcp --home ~/gohvio-acme            # stdio server for any MCP client
"""
from __future__ import annotations

import argparse
import logging
import os
import sys
from pathlib import Path


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="gohvio-lumi-mcp", description="Gohvio Lumi MCP server (stdio).")
    ap.add_argument("command", nargs="?", choices=["serve", "init"], default="serve")
    ap.add_argument("--home", default=os.environ.get("GOHVIO_HOME", ""),
                    help="this business's installation folder (or set GOHVIO_HOME)")
    ap.add_argument("--id", help="init: installation id, e.g. acme")
    ap.add_argument("--name", default="", help="init: business name")
    args = ap.parse_args(argv)
    if not args.home:
        ap.error("--home (or GOHVIO_HOME) is required: one folder per business")
    home = Path(args.home)
    # stdout is the MCP channel: logs go to stderr only, and never include secrets.
    logging.basicConfig(stream=sys.stderr, level=logging.WARNING)
    if args.command == "init":
        from lumi.instance import InstanceError, init_home
        if not args.id:
            ap.error("init needs --id")
        try:
            path = init_home(home, args.id, args.name)
        except (InstanceError, ValueError) as e:
            print(getattr(e, "message", str(e)), file=sys.stderr)
            return 1
        print(f"Created installation at {path}. Edit business/definitions.yaml and sources.yaml.", file=sys.stderr)
        return 0
    from lumi.instance import InstanceError, loose_permissions
    from gohvio_mcp.server import build
    try:
        server = build(home)
    except InstanceError as e:
        print(f"{e.message} {e.next_step}", file=sys.stderr)
        return 1
    loose = loose_permissions(home.expanduser().resolve())
    if loose:
        print("Warning: other users on this machine can read parts of this installation, e.g. "
              f"{loose[0]}. Run: chmod -R go-rwx '{home}'", file=sys.stderr)
    server.run("stdio")
    return 0


if __name__ == "__main__":
    sys.exit(main())
