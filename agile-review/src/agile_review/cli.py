"""Command line interface. Handlers import what they need, to keep --help fast."""

import argparse
import sys
from collections.abc import Sequence
from pathlib import Path

from agile_review.errors import SetupError


def _handle_setup(args: argparse.Namespace) -> None:
    from agile_review.setup import run_setup

    run_setup(args.project, args.config, args.yes)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="agile-review",
        description="Targeted review of classifier detections for occupancy models.",
    )
    commands = parser.add_subparsers(dest="command", required=True)

    setup = commands.add_parser("setup", help="create a project from scores and media")
    setup.add_argument("project", type=Path, help="project folder to create")
    setup.add_argument(
        "--config", type=Path, help="read settings from this file instead of asking"
    )
    setup.add_argument(
        "--yes", action="store_true", help="build without asking for confirmation"
    )
    setup.set_defaults(handler=_handle_setup)
    return parser


def main(argv: Sequence[str] | None = None) -> None:
    args = build_parser().parse_args(argv)
    try:
        args.handler(args)
    except SetupError as error:
        sys.exit(f"Error: {error}")
    except EOFError:
        sys.exit("\nError: no answer given. Use --config and --yes to run unattended.")
    except KeyboardInterrupt:
        sys.exit("\nStopped.")
