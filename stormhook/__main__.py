"""Command line entry point: `stormhook` or `python -m stormhook`."""

import argparse

import uvicorn

from stormhook import __version__
from stormhook.app import create_app

# Not 5001, which readerboard uses and which is likely to be on the same Pi.
DEFAULT_PORT = 5002


def build_parser() -> argparse.ArgumentParser:
    """Describe the command line."""
    parser = argparse.ArgumentParser(
        prog="stormhook",
        description="Serve stormhook's HTTP interface.",
    )
    parser.add_argument("--version", action="version", version=f"stormhook {__version__}")
    parser.add_argument(
        "--host",
        default="127.0.0.1",
        help="address to listen on (default: %(default)s; the container uses 0.0.0.0)",
    )
    parser.add_argument(
        "--port", type=int, default=DEFAULT_PORT, help="port to listen on (default: %(default)s)"
    )
    return parser


def main(argv: list[str] | None = None) -> None:
    """Parse the command line and run the server in the foreground."""
    args = build_parser().parse_args(argv)
    uvicorn.run(create_app(), host=args.host, port=args.port)


if __name__ == "__main__":
    main()
