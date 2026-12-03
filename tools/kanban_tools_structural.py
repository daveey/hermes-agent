"""SQLite fallback handlers and registration entries for typed structural Kanban tools (v1).

When Aurora is enabled (``HERMES_AURORA_KANBAN=1``), ``_kanban_handler`` routes these tools
directly to ``hermes_cli.aurora_structural`` before entering the SQLite fallback bodies below.
"""
from __future__ import annotations

from collections.abc import Mapping
from contextlib import contextmanager
import json
import os
from typing import Any, Callable

from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_connect as kbc
from hermes_cli.aurora_structural import normalize_and_validate_wait, parse_iso_deadline
from hermes_cli.aurora_kanban import AuroraKanbanError
from tools.kanban_tools_schemas import (
    KANBAN_ASK_HUMAN_SCHEMA,
    KANBAN_DEPEND_ON_SCHEMA,
    KANBAN_WAIT_SCHEMA,
)
from tools.registry import tool_error


@contextmanager
def _tool_board(board: str | None):
    conn = kbc.connect(board=board)
    try:
        yield kb, conn
    finally:
        conn.close()


def _resolve_sqlite_tid(
    tool_name: str,
    args: dict[str, Any],
    worker_guard: Callable[[str, dict[str, Any]], str] | None = None,
) -> str:
    if worker_guard is not None:
        return worker_guard(tool_name, args)
    return str(args.get("task_id") or os.environ.get("HERMES_KANBAN_TASK") or "").strip()


def _resolve_sqlite_run_id(
    tid: str,
    worker_run_id: Callable[[str], int | None] | None = None,
) -> int | None:
    if worker_run_id is not None:
        return worker_run_id(tid)
    raw = str(os.environ.get("HERMES_KANBAN_RUN_ID") or "").strip()
    if not raw:
        return None
    try:
        return int(raw)
    except ValueError:
        return None


def handle_ask_human(
    args: dict[str, Any],
    *,
    worker_guard: Callable[[str, dict[str, Any]], str] | None = None,
    worker_run_id: Callable[[str], int | None] | None = None,
    **_kw: Any,
) -> str:
    tid = _resolve_sqlite_tid("kanban_ask_human", args, worker_guard)
    if not tid:
        return tool_error("task_id is required", code="missing_task_id")
    title = str(args.get("title") or "").strip()
    question = str(args.get("question") or title).strip()
    situation = str(args.get("situation") or "").strip()
    tried = str(args.get("tried") or "").strip()
    why_human = str(args.get("why_human") or "").strip()
    ask_kind = str(args.get("ask_kind") or "decision").strip()
    if not (title and situation and tried and why_human):
        return tool_error("title, situation, tried, and why_human are required", code="invalid_args")

    unblock_s = str(args.get("unblock_effect") or "continue with your decision").strip()
    archive_s = str(args.get("archive_effect") or "drop this card").strip()
    with _tool_board(args.get("board")) as (db, conn):
        changed = db.block_task(
            conn,
            tid,
            reason=f"{question} (Unblock = {unblock_s}; archive = {archive_s}.)",
            kind="needs_input",
            expected_run_id=_resolve_sqlite_run_id(tid, worker_run_id),
        )
    if not changed:
        return tool_error(f"kanban_ask_human: task {tid} could not be blocked (not found, wrong status, or run mismatch)")
    return json.dumps({"ok": True, "task_id": tid, "status": "blocked", "ask_kind": ask_kind})


def handle_wait(
    args: dict[str, Any],
    *,
    worker_guard: Callable[[str, dict[str, Any]], str] | None = None,
    worker_run_id: Callable[[str], int | None] | None = None,
    **_kw: Any,
) -> str:
    tid = _resolve_sqlite_tid("kanban_wait", args, worker_guard)
    if not tid:
        return tool_error("task_id is required", code="missing_task_id")
    raw_wait = args.get("wait")
    if not isinstance(raw_wait, Mapping):
        return tool_error("wait object is required", code="invalid_wait", status=400)
    try:
        deadline_at = parse_iso_deadline(args.get("deadline_at"), field_name="deadline_at")
        norm_wait = normalize_and_validate_wait(
            raw_wait=raw_wait,
            wake_check=args.get("wake_check"),
            until=deadline_at,
        )
    except AuroraKanbanError as exc:
        code = exc.detail.get("code") if isinstance(exc.detail, dict) else "invalid_wait"
        return tool_error(str(exc), code=code, status=exc.status or 400)

    note = str(args.get("note") or f"Waiting on {norm_wait['kind']}").strip()
    reason = f"SCHEDULED_UNTIL={deadline_at} — {note}"
    with _tool_board(args.get("board")) as (db, conn):
        changed = db.schedule_task(
            conn,
            tid,
            reason=reason,
            expected_run_id=_resolve_sqlite_run_id(tid, worker_run_id),
        )
    if not changed:
        return tool_error(f"kanban_wait: task {tid} could not be scheduled (not found, wrong status, or run mismatch)")
    return json.dumps({"ok": True, "task_id": tid, "status": "scheduled", "wait": norm_wait, "deadline_at": deadline_at})


def handle_depend_on(
    args: dict[str, Any],
    *,
    worker_guard: Callable[[str, dict[str, Any]], str] | None = None,
    worker_run_id: Callable[[str], int | None] | None = None,
    **_kw: Any,
) -> str:
    tid = _resolve_sqlite_tid("kanban_depend_on", args, worker_guard)
    if not tid:
        return tool_error("task_id is required", code="missing_task_id")
    prereqs = [str(x).strip() for x in (args.get("prerequisite_card_ids") or ()) if str(x).strip()]
    if not prereqs:
        return tool_error("prerequisite_card_ids must be non-empty", code="invalid_args")
    if tid in prereqs:
        return tool_error(f"card {tid} cannot depend on itself", code="self_dependency")
    note = str(args.get("note") or f"Waiting on {', '.join(prereqs)}").strip()
    with _tool_board(args.get("board")) as (db, conn):
        run_id = _resolve_sqlite_run_id(tid, worker_run_id)
        for prereq in prereqs:
            db.link_tasks(conn, parent_id=prereq, child_id=tid, expected_child_run_id=run_id)
        if run_id is not None:
            changed = db.block_task(conn, tid, reason=note, kind="dependency", expected_run_id=run_id)
            if not changed:
                return tool_error(
                    f"kanban_depend_on: linked prerequisites, but task {tid} could not transition to dependency wait"
                )
    return json.dumps({"ok": True, "task_id": tid, "prerequisite_card_ids": prereqs})


def entries(
    wrap: Callable[[str], Callable[..., Any]],
    *,
    worker_guard: Callable[[str, dict[str, Any]], str] | None = None,
    worker_run_id: Callable[[str], int | None] | None = None,
) -> tuple[tuple[str, dict[str, Any], Callable[..., Any], str], ...]:
    def _bind(fn: Callable[..., str]) -> Callable[..., str]:
        def _bound(args: dict[str, Any], **kw: Any) -> str:
            return fn(args, worker_guard=worker_guard, worker_run_id=worker_run_id, **kw)
        return _bound

    return (
        ("kanban_ask_human", KANBAN_ASK_HUMAN_SCHEMA, wrap("kanban_ask_human")(_bind(handle_ask_human)), "🙋"),
        ("kanban_wait", KANBAN_WAIT_SCHEMA, wrap("kanban_wait")(_bind(handle_wait)), "⏳"),
        ("kanban_depend_on", KANBAN_DEPEND_ON_SCHEMA, wrap("kanban_depend_on")(_bind(handle_depend_on)), "🔗"),
    )
