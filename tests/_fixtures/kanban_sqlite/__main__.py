"""Subprocess harness for the historical local-board CLI oracle."""
from __future__ import annotations

import argparse

from . import kanban


def main() -> int:
    parser = argparse.ArgumentParser(prog="hermes-local-kanban-oracle")
    kanban.build_parser(parser.add_subparsers(dest="command"))
    args = parser.parse_args()
    return kanban.kanban_command(args)


if __name__ == "__main__":
    raise SystemExit(main())
