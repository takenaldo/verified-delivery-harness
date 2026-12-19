"""Command-line interface for running and inspecting the Verified Delivery Harness."""

from __future__ import annotations

import argparse
import json
import logging

from delivery_harness.config import HarnessSettings
from delivery_harness.front_door.server import FrontDoorServer


def _configure_logging(debug: bool) -> None:
    logging.basicConfig(
        level=logging.DEBUG if debug else logging.INFO,
        format="[%(asctime)s.%(msecs)03d] [%(levelname)s] [%(name)s] %(message)s",
        datefmt="%H:%M:%S",
    )


def main() -> None:
    parser = argparse.ArgumentParser(prog="delivery-harness", description="Verified Delivery Harness CLI")
    sub = parser.add_subparsers(dest="command", required=True)

    serve_p = sub.add_parser("serve", help="Start the Factory Contract v1 Front Door HTTP/MCP server")
    serve_p.add_argument("--host", default=None, help="Bind host (overrides HARNESS_HOST)")
    serve_p.add_argument("--port", type=int, default=None, help="Bind port (overrides HARNESS_PORT)")

    sub.add_parser("describe", help="Print the Factory Contract v1 describe() payload")

    args = parser.parse_args()
    settings = HarnessSettings.from_env()
    _configure_logging(settings.debug)
    server = FrontDoorServer(settings=settings)

    if args.command == "serve":
        try:
            server.serve_forever(host=args.host, port=args.port)
        except KeyboardInterrupt:
            server.stop()
    elif args.command == "describe":
        print(json.dumps(server.orchestrator.describe().to_dict(), indent=2))
        server.stop()


if __name__ == "__main__":
    main()
