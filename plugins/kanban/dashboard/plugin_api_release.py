"""Operator release & drag-to-ready helpers extracted from ``plugin_api.py``."""

from __future__ import annotations

from typing import Any, Callable, Optional


def drag_to_ready_with_release(conn, task_id: str, current_status: str) -> bool:
    """Move a blocked/scheduled/triage card to ready, honoring human force-release."""
    from hermes_cli import kanban_db
    from hermes_cli import kanban_spend_decision as _ksd

    if _ksd.pending(conn, task_id) or current_status == "triage":
        from hermes_cli import kanban_release

        res = kanban_release.release(
            conn, task_id, writer=kanban_release.human_writer("dashboard"), force=True
        )
        if res.get("ok"):
            return True
    if kanban_db.unblock_task(conn, task_id):
        return True
    from hermes_cli.kanban_terminal_guard import terminal_hold

    if terminal_hold(conn, task_id) is None:
        return kanban_db.unblock_task(conn, task_id, force=True)
    return False


def execute_release_task(
    conn,
    board: Optional[str],
    task_id: str,
    *,
    runs: Optional[int],
    note: Optional[str],
    force: bool,
    conflict_fn: Callable[[str], Exception],
    task_dict_fn: Callable[..., dict[str, Any]],
) -> dict[str, Any]:
    """Run ``kanban_release.release`` for the dashboard ``POST /tasks/{id}/release`` route."""
    from hermes_cli import kanban_db, kanban_release

    res = kanban_release.release(
        conn,
        task_id,
        runs=runs,
        note=note,
        writer=kanban_release.human_writer("dashboard"),
        board=board,
        force=force,
    )
    if not res.get("ok"):
        raise conflict_fn(res.get("message") or res.get("refusal") or "release refused")
    updated = kanban_db.get_task(conn, task_id)
    return {
        **res,
        "task": task_dict_fn(
            updated,
            current_run_started_at=kanban_db.current_run_started_ats(conn, [task_id]).get(task_id),
        ) if updated else None,
    }
