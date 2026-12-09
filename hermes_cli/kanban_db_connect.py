"""Fail-closed compatibility boundary for retired local Kanban storage."""

from __future__ import annotations

import contextlib
import os
from pathlib import Path
from typing import Any, Optional
from dataclasses import dataclass, field

class KanbanDbCorruptError(RuntimeError):
    """Raised when an existing kanban DB file fails integrity checks — a
    fail-closed guard against silently recreating a corrupt board (which would
    destroy the user's tasks). Carries the path and the backup made first."""

    def __init__(self, db_path: Path, backup_path: Optional[Path], reason: str):
        self.db_path = db_path
        self.backup_path = backup_path
        self.reason = reason
        super().__init__(
            f"Refusing to open corrupt kanban DB at {db_path}: {reason}. "
            f"Original preserved; backup at {str(backup_path) if backup_path is not None else 'unavailable'}."
        )

@dataclass
class RepairResult:
    """Outcome of :func:`repair_db`. ``status``: ``"ok"`` (already clean),
    ``"repaired"`` (index-only errors, REINDEX applied, re-check clean;
    ``backup_path`` is the pre-repair copy), ``"corrupt"`` (non-index error
    class, or re-check still dirty), ``"missing"`` (no / zero-byte file)."""

    status: str
    db_path: Path
    messages: list[str] = field(default_factory=list)
    post_repair_messages: list[str] = field(default_factory=list)
    backup_path: Optional[Path] = None
    reindexed: list[str] = field(default_factory=list)

def repair_db(db_path: Optional[Path]=None, *, board: Optional[str]=None) -> RepairResult:
    raise RuntimeError('Local Kanban storage has been retired; use AuroraKanbanClient or hermes kanban.')

def connect(db_path: Optional[Path]=None, *, board: Optional[str]=None) -> Any:
    raise RuntimeError('Local Kanban storage has been retired; use AuroraKanbanClient or hermes kanban.')

def init_db(db_path: Optional[Path]=None, *, board: Optional[str]=None) -> Path:
    raise RuntimeError('Local Kanban storage has been retired; use AuroraKanbanClient or hermes kanban.')

def _assert_not_delegated_child_mutation(path: str | Path | None = None) -> None:
    """Reject Kanban mutations from ``delegate_task`` child contexts.

    The tool/CLI fast-fail guards are UX, not a trust boundary (a child can shell
    out or import this module); the invariant lives here so every ``write_txn``
    user and board-metadata mutator fails closed before touching durable state.
    *path* is the board DB / metadata root being mutated; ``None`` means the
    lineage's own board (``kanban_home()``).
    """
    from agent.delegation_context import kanban_path_is_fenced

    if kanban_path_is_fenced(_kb.kanban_home() if path is None else path):
        raise PermissionError("delegate_task child contexts cannot mutate Kanban tasks or boards")

def _paths_refer_to_same_db(candidate: Path, live: Path) -> bool:
    with contextlib.suppress(OSError):
        if os.path.samefile(candidate, live):
            return True
    try:
        return candidate.resolve() == live.resolve()
    except OSError:
        return os.path.abspath(candidate) == os.path.abspath(live)

def assert_sqlite_write_allowed(conn: Any) -> None:
    raise RuntimeError('Local Kanban storage has been retired; use AuroraKanbanClient or hermes kanban.')

@contextlib.contextmanager
def connect_closing(db_path: Optional[Path] = None, *, board: Optional[str] = None):
    raise RuntimeError("Local Kanban storage has been retired; use AuroraKanbanClient or hermes kanban.")
    yield  # context-manager protocol; no resource can be acquired

@contextlib.contextmanager
def write_txn(conn: Any, *, allow_nested: bool = False):
    raise RuntimeError("Local Kanban transactions have been retired; use Aurora card operations.")
    yield

from hermes_cli import kanban_db as _kb
