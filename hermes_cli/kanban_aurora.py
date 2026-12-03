"""Backward-compatible facade for ``hermes_cli.aurora_kanban_dispatch``.

Previously duplicated 11 ``hermes kanban`` CLI handlers beside
``aurora_kanban_dispatch``; all Aurora CLI handlers now live in
:mod:`hermes_cli.aurora_kanban_dispatch` so there is one canonical dispatcher
and zero silent HTTP retry fallback.
"""

from __future__ import annotations

import argparse
from typing import Any

from hermes_cli import aurora_kanban_dispatch

HANDLERS = aurora_kanban_dispatch._CLI_HANDLERS


def run(args: argparse.Namespace, client: Any = None) -> int:
    """Dispatch an Aurora ``hermes kanban`` CLI invocation via ``aurora_kanban_dispatch``."""
    action = getattr(args, "kanban_action", None) or ""
    rc = aurora_kanban_dispatch.try_cli_dispatch(action, args, client=client)
    if rc is not None:
        return rc
    return aurora_kanban_dispatch._cli_err(
        f"kanban: {action!r} requires an Aurora control-plane configuration",
        2,
    )
