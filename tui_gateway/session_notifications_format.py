"""Kanban event notification text formatters shared between TUI gateway and gateway watchers.

Bodies are rebound onto server.py's globals at install time (``method_ctx.bind_module``),
and are also safe to import directly without server registration.
"""

from __future__ import annotations

from typing import Any, Optional

from .kanban_notice_text import (
    chat_wait_suffix as _kb_chat_wait,
    failure_suffix as _kb_failure,
    left_open_suffix as _kb_left_open,
    parent_unclaimed_suffix as _kb_parent_unclaimed,
    quota_episode_suffix as _kb_quota_episode,
    repin_suffix as _kb_repin_notice,
    timed_out_suffix as _kb_timed_out,
)
from .method_ctx import bind_module


def _kb_first_line(value: Any, limit: int) -> str:
    lines = str(value).strip().splitlines()
    return f"\n{lines[0][:limit]}" if lines else ""


def _kb_completed(task, payload: dict, title: str) -> str:
    from hermes_cli.kanban_artifact_receipt import format_receipt
    from hermes_cli.kanban_final_send import public_summary

    handoff = (
        _kb_first_line(payload["summary"], 200)
        if payload.get("summary")
        else _kb_first_line(public_summary(getattr(task, "result", None)), 160)
    )
    return f" done — {title}{handoff}{_kb_left_open(payload)}{format_receipt(payload)}"


# kind -> (glyph, suffix after "Kanban <id>"); silent kinds (archived/unblocked) are absent → None.
def _kb_spend_budget(task, payload, title):
    from hermes_cli.kanban_spend_decision import notice

    return ": " + notice({**(payload or {}), "task_id": getattr(task, "id", None)})


def _kb_decision_requested(payload, *, parent=False):
    from hermes_cli.kanban_decision_ask import notice_text
    from hermes_cli.kanban_parent_held import text

    return ": " + (text(payload) if parent else notice_text(payload))


def _kb_park_progress(payload):
    from hermes_cli.kanban_done_tail import notice_text

    return ": " + notice_text(payload)


def _unproven_text(payload):
    from hermes_cli.kanban_wake_unproven import notice_text

    return notice_text(payload)


_KANBAN_EVENT_FORMATTERS = {
    "park_progress_notice": ("ℹ", lambda t, p, title: _kb_park_progress(p)),
    "decision_requested": ("❓", lambda t, p, title: _kb_decision_requested(p)),
    "parent_held": ("⏸", lambda t, p, title: _kb_decision_requested(p, parent=True)),
    "spend_budget_decision_ready": ("⏸", _kb_spend_budget),
    "request_withdrawn": (
        "ℹ",
        lambda t, p, title: " request withdrawn: the card was archived. "
        "No answer is needed for this request; this is not approval and not proof of completion.",
    ),
    "resolved_check_broken": ("⏸", lambda t, p, title: " blocked"),  # body rendered by block_notice in the formatter
    "resolved_check_lost": ("⏸", lambda t, p, title: " blocked"),
    "completed": ("✔", _kb_completed),
    "blocked": (
        "⏸",
        lambda t, p, title: " blocked" + (f": {str(p.get('reason'))[:160]}" if p.get("reason") else ""),
    ),
    "failure_finalized": ("✖", lambda t, p, title: _kb_failure("failure_finalized", p, title)),
    "gave_up": ("✖", lambda t, p, title: _kb_failure("gave_up", p, title)),
    "crashed": ("✖", lambda t, p, title: _kb_failure("crashed", p, title)),
    "timed_out": ("⏱", _kb_timed_out),
    "status": ("🔄", lambda t, p, title: f" → {p.get('status') or ''}"),
    "quota_episode_notice": ("⏳", lambda t, p, title: _kb_quota_episode(p)),
    "worker_repin_notice": ("⚠", lambda t, p, title: _kb_repin_notice(p)),
    "wake_probe_unproven_notice": ("⚠", lambda t, p, title: ": " + _unproven_text(p)),
    "dependency_parent_unclaimed": ("⏳", lambda t, p, title: _kb_parent_unclaimed(p)),
    "chat_wait_unclaimed": ("⏳", lambda t, p, title: _kb_chat_wait(p)),
}


def _format_kanban_event_text(sub: dict, task, ev, board_slug: str) -> Optional[str]:
    """Single-line notification text for one kanban event; wording mirrors gateway/kanban_watchers.py (reads the same
    as on Telegram). None for silent kinds."""
    from hermes_cli.kanban_failure_notice import provisional_failure

    if provisional_failure(ev):
        return None
    if (entry := _KANBAN_EVENT_FORMATTERS.get(getattr(ev, "kind", ""))) is None:
        return None
    glyph, fmt = entry
    task_id = sub.get("task_id", "")
    title = (getattr(task, "title", None) or task_id)[:120]
    who = getattr(task, "assignee", None) or ""
    prefix = f"{glyph} " + (f"[{board_slug}] " if board_slug else "") + (f"@{who} " if who else "")
    payload = getattr(ev, "payload", None) or {}
    if getattr(ev, "kind", "") in ("blocked", "resolved_check_broken", "resolved_check_lost"):
        from hermes_cli.kanban_block_notice import ask_update_notice, block_notice, is_metadata_only

        if ev.kind == "blocked" and is_metadata_only(payload):  # an ask amendment, not a new block [daveey]
            body = ask_update_notice(task, task_id, board_slug, payload, chat_id=sub.get("chat_id"))
            return f"{prefix}Kanban {task_id} {body}" if body is not None else None
        return f"{prefix}Kanban {task_id} " + block_notice(
            task,
            task_id,
            board_slug,
            reason=str(payload.get("reason") or ""),
            actor=str(payload.get("actor") or ""),
            drop_event=ev.kind if ev.kind != "blocked" else "",
        )
    if getattr(ev, "kind", "") == "completed":
        # A worker refused a send into this chat put its message in the summary as a FINAL SEND line. [daveey]
        from hermes_cli.kanban_artifact_receipt import format_receipt
        from hermes_cli.kanban_final_send import final_send_for_chat

        if final := final_send_for_chat(payload, str(sub.get("chat_id") or "")):
            return f"{prefix}Kanban {task_id} done — {title}\n{final}{_kb_left_open(payload)}{format_receipt(payload)}"
    return f"{prefix}Kanban {task_id}{fmt(task, payload, title)}"


def register(server) -> None:
    bind_module(globals(), server)
