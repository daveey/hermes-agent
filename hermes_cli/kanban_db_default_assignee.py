"""Kanban helpers; local persistence and dispatch are retired in favor of Aurora."""

from __future__ import annotations

from typing import Any

import logging

from typing import TYPE_CHECKING, Optional

if TYPE_CHECKING:
    from hermes_cli.kanban_db_dispatch import DispatchResult

def apply_default_assignee(conn: Any, task_id: str, assignee: str, *, dry_run: bool) -> bool:
    raise RuntimeError('Local Kanban storage has been retired; use AuroraKanbanClient or hermes kanban.')

def fill_default_assignee(conn: Any, task_id: str, default_assignee: Optional[str], result: DispatchResult, *, dry_run: bool) -> Optional[str]:
    raise RuntimeError('Local Kanban storage has been retired; use AuroraKanbanClient or hermes kanban.')

from hermes_cli import kanban_db as _kb
