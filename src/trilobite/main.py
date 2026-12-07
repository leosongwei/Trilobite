"""``trilobite`` entry point: argument parsing and mode dispatch.

Kept out of ``server.py`` so the CLI modes (``-t`` / ``-c``) do not pay for
importing FastAPI / uvicorn / the agent (~1.2s) before they connect to the
local server -- only ``-s`` (the web server) needs those. The CLI's startup
time is then dominated by the server itself coming up, not by our own imports.
"""

import argparse
import asyncio
import os
import sys


def main() -> None:
    parser = argparse.ArgumentParser(
        prog="trilobite",
        description="Trilobite coding agent. Starts the web server by default.",
    )
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("-s", "--server", action="store_true", help="start the web server (default)")
    mode.add_argument("-t", "--cli", dest="cli_new", action="store_true", help="CLI mode: start a new session")
    mode.add_argument("-c", "--continue", dest="cli_continue", action="store_true", help="CLI mode: continue this directory's newest session")
    parser.add_argument("working_dir", nargs="?", default=None, help="working dir for -t (default: cwd)")
    args = parser.parse_args()

    if args.cli_new or args.cli_continue:
        from src.trilobite.cli import run_cli

        working_dir = None if args.cli_continue else (args.working_dir or os.getcwd())
        try:
            asyncio.run(run_cli(working_dir, resume=args.cli_continue))
        except RuntimeError as e:  # server probe / spawn failures
            print(f"✗ {e}", file=sys.stderr)
            sys.exit(1)
        return

    from src.trilobite.server import main as run_server

    run_server()


if __name__ == "__main__":
    main()
