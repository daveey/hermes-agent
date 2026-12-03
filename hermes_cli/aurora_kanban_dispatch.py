"""Aurora Kanban CLI dispatcher and backward-compatible tool-dispatch facade.

Topical sibling of ``hermes_cli.aurora_kanban`` — re-exported from ``aurora_kanban``
for full backward compatibility. Agent tool dispatch lives in
:mod:`hermes_cli.kanban_aurora_tools` so there is one canonical tool dispatcher.
"""
from __future__ import annotations

import json
import os
import sys
from typing import TYPE_CHECKING, Any, Callable, Mapping

from hermes_cli import control_plane
from hermes_cli.kanban_aurora_tools import (
    COMPLETION_MARK,
    _continue_refusal,
    _create_stamp,
    _landed_wake_at,
    _schedule_fields,
    _stamp_created,
    _stamp_landed,
    _stamp_link,
    completion_digest,
)

if TYPE_CHECKING:
    from hermes_cli.aurora_kanban import AuroraKanbanClient


def _ak():
    from hermes_cli import aurora_kanban

    return aurora_kanban


def _join_text_arg(raw: Any, default: str = "") -> str:
    if isinstance(raw, (list, tuple)):
        return " ".join(str(x) for x in raw).strip() or default
    return str(raw or "").strip() or default


def _collect_cli_task_ids(args: Any) -> list[str]:
    raw_ids = getattr(args, "task_ids", None)
    tids = [str(x).strip() for x in raw_ids if str(x).strip()] if isinstance(raw_ids, (list, tuple)) else []
    if not tids:
        single = str(getattr(args, "task_id", None) or getattr(args, "id", "") or "").strip()
        if single:
            tids = [single]
    return tids


def _cli_list(args: Any, cli: AuroraKanbanClient, as_json: bool) -> int | None:
    ak = _ak()
    status = getattr(args, "status", None)
    lane = getattr(args, "board", None)
    if lane == "default":
        lane = None
    include_terminal = bool(getattr(args, "all", False) or status in ak.TERMINAL_STATUSES)
    cards = cli.list_cards(status=status, lane=lane, include_terminal=include_terminal, limit=500)
    if as_json:
        print(json.dumps({"source": "aurora", "tasks": [ak.translate_card(c) for c in cards]}, indent=2))
    else:
        print(f"Board: {lane or 'default'} (source: aurora, {len(cards)} cards)")
        for c in cards:
            print(f"▶ {c['id']}  {c.get('status') or ''!s:9s}  {c.get('lane') or 'default'!s:10s}  {c.get('title', '')}")
    return 0


def _cli_show(args: Any, cli: AuroraKanbanClient, as_json: bool) -> int | None:
    ak = _ak()
    tid = str(getattr(args, "task_id", None) or getattr(args, "id", "") or "").strip()
    if not tid:
        return None
    detail = ak.get_card_detail(tid, client=cli)
    if as_json:
        print(json.dumps(detail, indent=2))
        return 0
    t = detail["task"]
    print(f"{t['id']} [{t['status']}] ({t.get('lane', 'default')}) — {t['title']}")
    if t.get("body"):
        print(f"\n{t['body']}\n")
    if t.get("result"):
        print(f"Result:\n{t['result']}\n")
    if detail["runs"]:
        print(f"Runs ({len(detail['runs'])}):")
        for r in detail["runs"][:5]:
            print(f"  - {r['id']} worker={r['worker_id']} status={r['status']} outcome={r['outcome']}")
    if detail["comments"]:
        print(f"Comments ({len(detail['comments'])}):")
        for cm in detail["comments"][-10:]:
            print(f"  - [{cm['author']}] {cm['body']}")
    return 0


def _cli_create(args: Any, cli: AuroraKanbanClient, as_json: bool) -> int | None:
    ak = _ak()
    title = str(getattr(args, "title", "") or "").strip()
    if not title:
        return None
    # Same body input as the SQLite path: ``--body`` or ``--body-file`` (``-`` = stdin). hermes-hub create-task
    # sends the body on stdin; reading only ``args.body`` created every such card with an empty body.
    from hermes_cli.kanban_cli_body import read_body

    body_in, body_error = read_body(args)
    if body_error:
        print(body_error, file=sys.stderr)
        return 2
    # Stdin is now drained: if Aurora fails below, try_cli_dispatch returns None and the SQLite fallback
    # re-reads the body from args. Hand it the text we already read instead of an empty stdin.
    args.body, args.body_file = body_in, None
    body = str(body_in or "")
    lane = str(getattr(args, "board", None) or getattr(args, "tenant", None) or "default")
    raw_st = getattr(args, "status", None) or getattr(args, "initial_status", None)
    if getattr(args, "triage", False):
        status = "triage"
    elif raw_st in (None, "", "running"):
        # kanban_parser defaults --initial-status="running" to mean "runnable" (ready for claim)
        status = "ready"
    else:
        status = str(raw_st)
    priority = int(getattr(args, "priority", 0) or 0)
    caps = ak._parse_caps_arg(getattr(args, "runs_on", None)) or ak._parse_caps_arg(getattr(args, "requires", None))
    parents = list(getattr(args, "parent", None) or getattr(args, "parents", None) or ())
    skills = ak._parse_caps_arg(getattr(args, "skills", None) or getattr(args, "skill", None))
    ws_kind = str(getattr(args, "workspace_kind", None) or getattr(args, "workspace", None) or "scratch")
    cp_card_id = os.environ.get("HERMES_CONTROL_PLANE_CARD_ID")  # health: allow HX002 -- worker control-plane card id injected by worker daemon
    default_tid = str(cp_card_id or os.environ.get("HERMES_KANBAN_TASK") or "").strip()
    owning_sid = ak._resolve_create_owning_session(
        getattr(args, "session_id", None),
        default_tid=default_tid,
        src_env=os.environ,
        client=cli,
    )
    hr = ak._parse_human_request_arg(getattr(args, "human_request", None))
    res = ak.create_card_from_fields(
        title=title,
        body=body,
        lane=lane,
        status=status,
        priority=priority,
        created_by=str(getattr(args, "created_by", None) or "cli"),
        assignee=getattr(args, "assignee", None),
        required_capabilities=caps,
        skills=skills,
        model_override=getattr(args, "model_override", None) or getattr(args, "model", None),
        provider_override=getattr(args, "provider_override", None) or getattr(args, "provider", None),
        reasoning_effort=getattr(args, "reasoning_effort", None),
        workspace_kind=ws_kind,
        branch_name=getattr(args, "branch", None),
        owning_session_id=owning_sid,
        depends_on=parents,
        idempotency_key=getattr(args, "idempotency_key", None),
        human_request=hr,
        metadata=_create_stamp(status, parents) or None,
        client=cli,
    )
    _stamp_created(cli, res, actor=str(getattr(args, "created_by", None) or "cli"))
    if as_json:
        # Top-level ``id`` like the SQLite path's ``create --json``: hermes-hub reads it as the receipt's task id.
        card_id = (res.get("card") or {}).get("id")
        print(json.dumps({"id": card_id, **res} if card_id else res, indent=2))
    else:
        print(res["card"]["id"])
    return 0


def _cli_comment(args: Any, cli: AuroraKanbanClient, as_json: bool) -> int | None:
    ak = _ak()
    tid = str(getattr(args, "task_id", None) or getattr(args, "id", "") or "").strip()
    raw_txt = getattr(args, "text", None) or getattr(args, "body", None) or getattr(args, "message", "")
    body = _join_text_arg(raw_txt)
    if not tid or not body:
        return None
    res = ak.post_card_comment(tid, body, author=str(getattr(args, "author", None) or "cli"), client=cli)
    if as_json:
        print(json.dumps(res, indent=2))
    else:
        print(f"Commented on {tid} (aurora)")
    return 0


def _make_cli_card_action(action: str) -> Callable[[Any, AuroraKanbanClient, bool], int | None]:
    def _handler(args: Any, cli: AuroraKanbanClient, as_json: bool) -> int | None:
        ak = _ak()
        tids = _collect_cli_task_ids(args)
        if not tids:
            return None
        raw_note = getattr(args, "note", None) or getattr(args, "reason", None)
        note = _join_text_arg(raw_note) or None if raw_note else None
        results = [ak.perform_card_action(tid, action, actor="cli", note=note, client=cli) for tid in tids]
        if as_json:
            print(json.dumps({"ok": True, "source": "aurora", "results": results}, indent=2))
        else:
            for tid in tids:
                print(f"{action} OK on {tid} (aurora)")
        return 0

    return _handler


def _cli_move(args: Any, cli: AuroraKanbanClient, as_json: bool) -> int | None:
    ak = _ak()
    tid = str(getattr(args, "task_id", None) or getattr(args, "id", "") or "").strip()
    new_st = str(getattr(args, "status", None) or getattr(args, "to", "") or "").strip()
    caps = ak._parse_caps_arg(getattr(args, "runs_on", None))
    if getattr(args, "pool", False) and "pool:worker" not in caps:
        caps.append("pool:worker")
    fields: dict[str, Any] = {}
    if new_st:
        fields["status"] = new_st
    if caps:
        fields["required_capabilities"] = caps
    if not tid or not fields:
        return None
    res = ak.patch_card(tid, fields, actor="cli", client=cli)
    if as_json:
        print(json.dumps(res, indent=2))
    else:
        print(f"Moved {tid} -> {fields} (aurora)")
    return 0


def _cli_complete(args: Any, cli: AuroraKanbanClient, as_json: bool) -> int | None:
    ak = _ak()
    tids = _collect_cli_task_ids(args)
    if not tids:
        return None
    summary = getattr(args, "result", None) or getattr(args, "summary", None) or getattr(args, "note", None) or "Completed via CLI"
    results = [ak.patch_card(tid, {"status": "done", "result": str(summary)}, actor="cli", client=cli) for tid in tids]
    if as_json:
        print(json.dumps({"ok": True, "source": "aurora", "results": results}, indent=2))
    else:
        for tid in tids:
            print(f"Completed {tid} (aurora)")
    return 0


def _cli_block(args: Any, cli: AuroraKanbanClient, as_json: bool) -> int | None:
    ak = _ak()
    tid = str(getattr(args, "task_id", None) or getattr(args, "id", "") or "").strip()
    if not tid:
        return None
    raw_reason = getattr(args, "reason", None) or getattr(args, "question", None) or "Blocked via CLI"
    reason = _join_text_arg(raw_reason, default="Blocked via CLI")
    block_kind = str(getattr(args, "kind", None) or "human")
    if block_kind == "human" and ak._SCHEDULED_UNTIL_RE.search(reason):
        block_kind = "time"
    fields: dict[str, Any] = {"status": "blocked", "block_kind": block_kind, "blocking_question": reason}
    hr = ak._parse_human_request_arg(getattr(args, "human_request", None))
    if hr is not None:
        fields["human_request"] = hr
    res = ak.patch_card(tid, fields, actor="cli", client=cli)
    _stamp_landed(cli, tid, res, kind="blocked", actor="cli")
    if as_json:
        print(json.dumps(res, indent=2))
    else:
        print(f"Blocked {tid} (aurora)")
    return 0


def _cli_schedule(args: Any, cli: AuroraKanbanClient, as_json: bool) -> int | None:
    ak = _ak()
    tid = str(getattr(args, "task_id", None) or getattr(args, "id", "") or "").strip()
    if not tid:
        return None
    raw_reason = getattr(args, "reason", None) or getattr(args, "note", None)
    reason = _join_text_arg(raw_reason) if raw_reason else ""
    wake_check = str(getattr(args, "wake_check", None) or getattr(args, "check", None) or "").strip()
    wake_every = getattr(args, "every", None) or getattr(args, "wake_every", None)
    until = str(
        getattr(args, "deadline_at", None)
        or getattr(args, "until", None)
        or getattr(args, "scheduled_until", None)
        or ""
    ).strip()
    raw_awaiting = getattr(args, "awaiting", None)
    try:
        awaiting = ak._normalize_awaiting(raw_awaiting, getattr(args, "awaiting_why", None))
        fields = _schedule_fields(
            reason=reason,
            wake_check=wake_check,
            wake_every=wake_every,
            until=until,
            awaiting=awaiting,
            raw_awaiting=raw_awaiting,
            wait=getattr(args, "wait", None),
            awaiting_why=getattr(args, "awaiting_why", None),
            check_every=getattr(args, "check_every", None),
            clock_only=bool(getattr(args, "clock_only", False)),
        )
    except ak.AuroraKanbanError as exc:
        print(f"kanban schedule: {exc}", file=sys.stderr)
        return 2
    res = ak.patch_card(tid, fields, actor="cli", client=cli)
    if as_json:
        print(json.dumps(res, indent=2))
    else:
        print(f"Scheduled {tid} (aurora)")
    return 0


def _cli_wait_check(args: Any, cli: AuroraKanbanClient, as_json: bool) -> int | None:
    ak = _ak()
    target_id = str(
        getattr(args, "target_id", None)
        or getattr(args, "target", None)
        or getattr(args, "task_id", None)
        or getattr(args, "id", None)
        or ""
    ).strip()
    if not target_id:
        return None
    detail = cli.get_card(target_id)
    card = detail.get("card") if isinstance(detail, dict) and isinstance(detail.get("card"), dict) else detail
    cur_status = str((card or {}).get("status") or "").strip().lower()
    raw_until = getattr(args, "until", None)
    raw_from = getattr(args, "from_status", None) or getattr(args, "from", None) or getattr(args, "since", None)
    if raw_until:
        wanted = {s.strip().lower() for s in str(raw_until).split(",") if s.strip()}
        ready = cur_status in wanted
    elif raw_from:
        still_in = {s.strip().lower() for s in str(raw_from).split(",") if s.strip()}
        ready = cur_status not in still_in
    else:
        ready = cur_status in ak.TERMINAL_STATUSES
    if not as_json:
        print(f"{target_id}: status={cur_status} ready={ready} (aurora)")
    else:
        print(json.dumps({"ok": ready, "task_id": target_id, "status": cur_status, "source": "aurora"}))
    return 0 if ready else 1


def _cli_wait_comment(args: Any, cli: AuroraKanbanClient, _as_json: bool) -> int | None:
    target_id = str(getattr(args, "task_id", None) or getattr(args, "id", None) or "").strip()
    if not target_id:
        return None
    detail = cli.get_card(target_id)
    comments = list(detail.get("comments") or []) if isinstance(detail, dict) else []
    after_id = getattr(args, "after_id", None)
    from_card = str(getattr(args, "from_card", None) or "").strip()
    skip_system = bool(getattr(args, "skip_system", False))
    for cm in comments:
        cm_id = cm.get("id")
        try:
            if after_id is not None and int(cm_id) <= int(after_id):
                continue
        except (TypeError, ValueError):
            pass
        author = str(cm.get("author") or "").strip().lower()
        if skip_system and author in ("system", "control-plane", "worker-scaler", "wake-runner"):
            continue
        if from_card and from_card not in str(cm.get("body") or "") and from_card not in author:
            continue
        return 0
    return 1


def _cli_edit(args: Any, cli: AuroraKanbanClient, as_json: bool) -> int | None:
    ak = _ak()
    tid = str(getattr(args, "task_id", None) or getattr(args, "id", "") or "").strip()
    if not tid:
        return None
    fields: dict[str, Any] = {}
    for attr, dst in (
        ("title", "title"),
        ("body", "body"),
        ("priority", "priority"),
        ("result", "result"),
        ("assignee", "assignee"),
        ("model", "model_override"),
        ("provider", "provider_override"),
        ("reasoning_effort", "reasoning_effort"),
        ("branch", "branch_name"),
        ("completion_contract", "completion_contract"),
    ):
        val = getattr(args, attr, None)
        if val is not None:
            fields[dst] = val
    raw_requires = getattr(args, "requires", None)
    if raw_requires is not None:
        fields["required_capabilities"] = ak._parse_caps_arg(raw_requires)
    if not fields:
        return None
    res = ak.patch_card(tid, fields, actor="cli", client=cli)
    if as_json:
        print(json.dumps(res, indent=2))
    else:
        print(f"Updated {tid} (aurora)")
    return 0


def _cli_link(args: Any, cli: AuroraKanbanClient, as_json: bool) -> int | None:
    ak = _ak()
    parent_id = str(getattr(args, "parent_id", None) or getattr(args, "parent", "") or "").strip()
    child_id = str(getattr(args, "child_id", None) or getattr(args, "child", "") or "").strip()
    if not parent_id or not child_id:
        return None
    res = ak.link_cards(parent_id, child_id, client=cli)
    _stamp_link(cli, child_id, res, actor="cli")
    if as_json:
        print(json.dumps(res, indent=2))
    else:
        print(f"Linked {parent_id} -> {child_id} (aurora)")
    return 0


def _cli_unlink(args: Any, cli: AuroraKanbanClient, as_json: bool) -> int | None:
    ak = _ak()
    parent_id = str(getattr(args, "parent_id", None) or getattr(args, "parent", "") or "").strip()
    child_id = str(getattr(args, "child_id", None) or getattr(args, "child", "") or "").strip()
    if not parent_id or not child_id:
        return None
    res = ak.unlink_cards(parent_id, child_id, client=cli)
    if as_json:
        print(json.dumps(res, indent=2))
    else:
        print(f"Unlinked {parent_id} -/-> {child_id} (aurora)")
    return 0


def _cli_governors(_args: Any, cli: AuroraKanbanClient, as_json: bool) -> int | None:
    ak = _ak()
    cfg = ak.get_governors_config(client=cli)
    if as_json:
        print(json.dumps(cfg, indent=2))
    else:
        print(f"Aurora Governors ({cfg['control_plane_url']}, {cfg['online_workers']} online workers / {cfg['fleet_max_slots']} slots):")
        for l in cfg["lanes"]:
            print(
                f"  {l['name']:12s} paused={l['paused']!s:5s} approval={l['require_human_approval']!s:5s} "
                f"cap={l['daily_card_cap']!s:4s} running={l['running']} ready={l['ready']} blocked={l['blocked']}"
            )
    return 0


def _cli_stranded(args: Any, cli: AuroraKanbanClient, as_json: bool) -> int:
    from hermes_cli.stranded.cli import command
    return command(args, cli, as_json)


_CLI_HANDLERS: dict[str, Callable[[Any, AuroraKanbanClient, bool], int | None]] = {
    "stranded": _cli_stranded,
    "list": _cli_list,
    "ls": _cli_list,
    "show": _cli_show,
    "create": _cli_create,
    "comment": _cli_comment,
    "archive": _make_cli_card_action("archive"),
    "unblock": _make_cli_card_action("unblock"),
    "release": _make_cli_card_action("release"),
    "reclaim": _make_cli_card_action("reclaim"),
    "move": _cli_move,
    "complete": _cli_complete,
    "block": _cli_block,
    "schedule": _cli_schedule,
    "edit": _cli_edit,
    "link": _cli_link,
    "unlink": _cli_unlink,
    "governors": _cli_governors,
    "lanes": _cli_governors,
    "wait-check": _cli_wait_check,
    "wait-comment": _cli_wait_comment,
}


def try_cli_dispatch(action: str, args: Any, *, client: AuroraKanbanClient | None = None) -> int | None:
    """Handle ``hermes kanban`` CLI verbs directly against Aurora when Aurora is enabled.

    Returns an integer shell exit code when handled, or ``None`` to fall through to
    ``kanban_aurora`` or local SQLite CLI.
    """
    ak = _ak()
    if not (ak.is_enabled() or control_plane.configured_url()):
        return None
    handler = _CLI_HANDLERS.get(action)
    if handler is None:
        return None
    base_url = ak._env_lookup(("HERMES_AURORA_CP_URL", "HERMES_CONTROL_PLANE_URL")) or control_plane.configured_url() or None
    api_token = ak.control_plane_token() or control_plane.configured_token()
    cli = client or ak.AuroraKanbanClient(base_url=base_url, api_token=api_token)
    as_json = bool(getattr(args, "json", False))
    try:
        return handler(args, cli, as_json)
    except ak.AuroraKanbanError:
        return None


def try_tool_dispatch(
    tool_name: str,
    args: Mapping[str, Any],
    *,
    client: AuroraKanbanClient | None = None,
    env: Mapping[str, str] | None = None,
    actor: str | None = None,
    **extra_kw: Any,
) -> str | None:
    """Delegate agent ``kanban_*`` tool dispatch to :func:`hermes_cli.kanban_aurora_tools.try_tool_dispatch`."""
    from hermes_cli import kanban_aurora_tools

    src_env = os.environ if env is None else env
    resolved_actor = actor or str((args or {}).get("author") or src_env.get("HERMES_PROFILE") or "agent").strip() or "agent"
    return kanban_aurora_tools.try_tool_dispatch(
        tool_name,
        args,
        actor=resolved_actor,
        env=env,
        client=client,
        **extra_kw,
    )
