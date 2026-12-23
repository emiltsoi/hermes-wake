"""wake — the agent-facing CLI entry point."""

from __future__ import annotations

import sys

from .observer import cli_main


def main(argv=None):
    return cli_main(sys.argv[1:] if argv is None else argv)


if __name__ == "__main__":
    sys.exit(main())
