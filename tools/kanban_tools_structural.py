"""SQLite fallback handlers and registration entries for typed structural Kanban tools (v1).

When Aurora is enabled (``HERMES_AURORA_KANBAN=1`` or ``control_plane.url``), ``_kanban_handler`` routes
these tools directly to ``hermes_cli.aurora_structural`` before entering the SQLite fallback bodies below.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Callable, Sequence

from hermes_cli.aurora_kanban import AuroraKanbanError
from hermes_cli.aurora_structural import (
    NO_CHOICE_REQUIRED_ASK_KINDS,
    VALID_ASK_KINDS,
    normalize_and_validate_wait,
    normalize_ask_choices,
    parse_iso_deadline,
    reject_ephemeral_wake_check,
)
from tools.kanban_tools_schemas import (
    KANBAN_ASK_HUMAN_SCHEMA,
    KANBAN_DEPEND_ON_SCHEMA,
    KANBAN_WAIT_SCHEMA,
)
from tools.registry import tool_error


@dataclass(frozen=True)
class SqliteStructuralRuntime:
    worker_guard: Callable[[str, dict[str, Any]], str]
    board: Callable[..., Any]
    worker_run_id: Callable[[str], int | None]
    check: Callable[[Any, str], None]
    redact: Callable[[Any], str]
    ok: Callable[..., str]
    ok_landed: Callable[..., str]


def resolve_sqlite_schedule_reason_and_wait(
    args: dict[str, Any],
    *,
    base_reason: str | None,
    redact_fn: Callable[[Any], str],
) -> tuple[str | None, dict[str, Any] | None]:
    """Validate optional ``deadline_at``/``until``/``wait`` on SQLite ``kanban_schedule`` and fold deadline into ``reason``."""
    raw_until = str(args.get("deadline_at") or args.get("scheduled_until") or args.get("until") or "").strip()
    raw_wc = args.get("wake_check") or args.get("check_cmd") or args.get("check")
    if raw_wc is not None:
        reject_ephemeral_wake_check(str(raw_wc))
    try:
        resolved_until = parse_iso_deadline(raw_until, field_name="deadline_at") if raw_until else ""
        norm_wait: dict[str, Any] | None = None
        if args.get("wait") is not None or raw_wc is not None or resolved_until:
            norm_wait = normalize_and_validate_wait(
                raw_wait=args.get("wait"),
                wake_check=raw_wc,
                until=resolved_until,
                clock_only=args.get("clock_only") is True,
            )
    except AuroraKanbanError:
        raise
    eff_reason = base_reason
    if resolved_until and "SCHEDULED_UNTIL=" not in (eff_reason or ""):
        prefix = f"SCHEDULED_UNTIL={resolved_until}"
        eff_reason = redact_fn(f"{prefix} — {eff_reason}" if eff_reason else prefix)
    return eff_reason, norm_wait


def _make_ask_human_handler(rt: SqliteStructuralRuntime) -> Callable[..., str]:
    def handle_ask_human(args: dict[str, Any], **_kw: Any) -> str:
        tid = rt.worker_guard("kanban_ask_human", args)
        ask_kind = str(args.get("ask_kind") or "").strip().lower()
        if ask_kind not in VALID_ASK_KINDS:
            return tool_error(f"ask_kind must be one of {sorted(VALID_ASK_KINDS)}", code="invalid_ask_kind")
        title = str(args.get("title") or "").strip()
        question = str(args.get("question") or title).strip() or title
        situation = str(args.get("situation") or "").strip()
        tried = str(args.get("tried") or "").strip()
        why_human = str(args.get("why_human") or "").strip()
        if not (title and situation and tried and why_human):
            return tool_error("title, situation, tried, and why_human are required", code="invalid_args")

        rec_id = str(args.get("recommended_choice_id") or "").strip() or None
        try:
            choices = normalize_ask_choices(args.get("choices"), recommended_choice_id=rec_id, redact_text=True)
        except AuroraKanbanError as exc:
            code = exc.detail.get("code") if isinstance(exc.detail, dict) else "invalid_choices"
            return tool_error(str(exc), code=code, status=exc.status or 400)
        if ask_kind not in NO_CHOICE_REQUIRED_ASK_KINDS and len(choices) < 2:
            return tool_error(
                f"ask_kind={ask_kind!r} requires at least 2 structured choices",
                code="missing_choices",
            )

        choice_lines = [
            f"- {c['id']}: {c['label']} ({c['consequence']})"
            for c in choices
        ]
        formatted_reason = rt.redact(
            f"{question}\nSituation: {situation}\nTried: {tried}\nWhy human: {why_human}"
            + ("\nOptions:\n" + "\n".join(choice_lines) if choice_lines else "")
        )
        with rt.board(args.get("board")) as (kb, conn):
            ok = kb.block_task(
                conn,
                tid,
                reason=formatted_reason,
                kind="needs_input",
                expected_run_id=rt.worker_run_id(tid),
            )
            rt.check(ok, f"could not place human hold on {tid} (unknown id or not in running/ready)")
            return rt.ok_landed(kb, conn, tid, "blocked", ask_kind=ask_kind, block_kind="needs_input")

    return handle_ask_human


def _make_wait_handler(rt: SqliteStructuralRuntime) -> Callable[..., str]:
    def handle_wait(args: dict[str, Any], **_kw: Any) -> str:
        tid = rt.worker_guard("kanban_wait", args)
        try:
            deadline_at = parse_iso_deadline(args.get("deadline_at"), field_name="deadline_at")
            norm_wait = normalize_and_validate_wait(
                raw_wait=args.get("wait"),
                wake_check=args.get("wake_check"),
                until=deadline_at,
            )
        except AuroraKanbanError as exc:
            code = exc.detail.get("code") if isinstance(exc.detail, dict) else "invalid_wait"
            return tool_error(str(exc), code=code, status=exc.status or 400)

        note = str(args.get("note") or f"Waiting on {norm_wait['kind']}").strip()
        reason = rt.redact(f"SCHEDULED_UNTIL={deadline_at} — {note}")
        with rt.board(args.get("board")) as (kb, conn):
            task = kb.get_task(conn, tid)
            rt.check(not (task and task.goal_mode), "goal_mode tasks cannot be parked with kanban_wait")
            ok = kb.schedule_task(conn, tid, reason=reason, expected_run_id=rt.worker_run_id(tid))
            rt.check(ok, f"could not schedule {tid} (unknown id or not in todo/ready/running/blocked)")
            return rt.ok_landed(kb, conn, tid, "scheduled", wait=norm_wait, deadline_at=deadline_at)

    return handle_wait


def _make_depend_on_handler(rt: SqliteStructuralRuntime) -> Callable[..., str]:
    def handle_depend_on(args: dict[str, Any], **_kw: Any) -> str:
        tid = rt.worker_guard("kanban_depend_on", args)
        raw_prereqs = args.get("prerequisite_card_ids")
        if not isinstance(raw_prereqs, Sequence) or isinstance(raw_prereqs, (str, bytes)):
            return tool_error("prerequisite_card_ids must be a non-empty array", code="invalid_args")
        prereqs = list(dict.fromkeys(str(x).strip() for x in raw_prereqs if str(x).strip()))
        if not prereqs:
            return tool_error("prerequisite_card_ids must be non-empty", code="invalid_args")
        if tid in prereqs:
            return tool_error(f"card {tid} cannot depend on itself", code="self_dependency")
        note = rt.redact(str(args.get("note") or f"Waiting on {', '.join(prereqs)}").strip())
        run_id = rt.worker_run_id(tid)
        with rt.board(args.get("board")) as (kb, conn):
            for prereq in prereqs:
                kb.link_tasks(conn, parent_id=prereq, child_id=tid, expected_child_run_id=run_id)
            if run_id is not None:
                ok = kb.block_task(conn, tid, reason=note, kind="dependency", expected_run_id=run_id)
                rt.check(ok, f"could not transition {tid} into dependency wait")
                return rt.ok_landed(kb, conn, tid, "todo", prerequisite_card_ids=prereqs)
            return rt.ok(task_id=tid, prerequisite_card_ids=prereqs)

    return handle_depend_on


def entries(
    wrap: Callable[[str], Callable[..., Any]],
    runtime: SqliteStructuralRuntime,
) -> tuple[tuple[str, dict[str, Any], Callable[..., Any], str], ...]:
    return (
        ("kanban_ask_human", KANBAN_ASK_HUMAN_SCHEMA, wrap("kanban_ask_human")(_make_ask_human_handler(runtime)), "🙋"),
        ("kanban_wait", KANBAN_WAIT_SCHEMA, wrap("kanban_wait")(_make_wait_handler(runtime)), "⏳"),
        ("kanban_depend_on", KANBAN_DEPEND_ON_SCHEMA, wrap("kanban_depend_on")(_make_depend_on_handler(runtime)), "🔗"),
    )
