"""Aurora Kanban CLI and agent-tool dispatchers.

Topical sibling of ``hermes_cli.aurora_kanban`` — re-exported from ``aurora_kanban``
for full backward compatibility.
"""
from __future__ import annotations

from datetime import UTC, datetime, timedelta
import hashlib
import json
import logging
import os
import sys
from typing import TYPE_CHECKING, Any, Callable, Mapping
import urllib.parse

if TYPE_CHECKING:
    from hermes_cli.aurora_kanban import AuroraKanbanClient

_log = logging.getLogger(__name__)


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
        metadata=_create_stamp(status, parents) or None,
        client=cli,
    )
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
    res = ak.patch_card(
        tid,
        {"status": "blocked", "block_kind": block_kind, "blocking_question": reason},
        actor="cli",
        client=cli,
    )
    _stamp_landed(cli, tid, res, kind="blocked", actor="cli")
    if as_json:
        print(json.dumps(res, indent=2))
    else:
        print(f"Blocked {tid} (aurora)")
    return 0


def _schedule_fields(reason: str, wake_check: str, wake_every: Any, until: str, *,
                     awaiting: Any = None, awaiting_why: Any = None,
                     check_every: Any = None, clock_only: bool = False) -> dict[str, Any]:
    """PATCH fields for a park: the honored wake (the park's own clock or the fixed 24 h backstop, t_98fddbcad25344d6)
    and its escalation deadline, written in the same request as the status change."""
    from hermes_cli import aurora_actionability_stamp as stamp
    ak = _ak()
    now = int(datetime.now(UTC).timestamp())
    meta = ak._build_schedule_metadata(
        reason=reason, wake_check=wake_check, wake_every=wake_every, until=until,
        awaiting=awaiting, awaiting_why=awaiting_why, check_every=check_every, clock_only=clock_only,
    )
    meta.setdefault("awaiting", None)
    meta["clock_only"] = bool(clock_only)
    meta["scheduled_until"] = stamp.wake_backstop(str(meta.get("scheduled_until") or ""), now=now)
    meta[stamp.KEY] = stamp.policy("scheduled", kind="scheduled", now=now,
                                   wake_at=stamp.epoch(meta["scheduled_until"]))
    return {"status": "scheduled", "metadata": meta}


def _stamp_landed(cli: AuroraKanbanClient, tid: str, res: Any, *, kind: str, actor: str, parents: bool = False) -> None:
    """Stamp the deadline for the status the write actually landed in (read from its reply, never assumed)."""
    from hermes_cli import aurora_actionability_stamp as stamp
    card = (res or {}).get("card") if isinstance(res, Mapping) else None
    status = card.get("status") if isinstance(card, Mapping) else None
    if isinstance(status, str) and isinstance(card, Mapping):
        wake_at = _landed_wake_at(card) if status == "scheduled" else None
        parked_at = int(datetime.now(UTC).timestamp()) if status == "scheduled" else stamp.epoch(card.get("blocked_at"))
        if parked_at is not None:
            stamp.stamp(cli, tid, status, kind=kind, actor=actor, now=parked_at,
                        wake_at=wake_at, parents=parents, expected_version=card.get("version"),
                        extra={"scheduled_until": stamp.iso(wake_at)} if wake_at else None)


def _landed_wake_at(card: Mapping[str, Any]) -> int | None:
    """The clock of a park the control plane chose itself: a block or blocked create whose question names
    ``SCHEDULED_UNTIL=<iso>`` lands ``scheduled`` with that wake in ``metadata.scheduled_until``
    (t_a964a1c87eb0422b). Read from the landed card, never re-parsed from the question."""
    from hermes_cli import aurora_actionability_stamp as stamp
    meta = card.get("metadata")
    wake = stamp.epoch(meta.get("scheduled_until")) if isinstance(meta, Mapping) else None
    return wake or stamp.epoch(card.get("scheduled_until"))


def _stamp_created(cli: AuroraKanbanClient, res: Any, *, actor: str) -> None:
    """A create the control plane landed as a timed ``scheduled`` park carries a stamp for the status it asked
    for (blocked), which the census rightly ignores; stamp the landed park once, bound to its own wake."""
    from hermes_cli import aurora_actionability_stamp as stamp
    card = res.get("card") if isinstance(res, Mapping) else None
    if not isinstance(card, Mapping) or card.get("status") != "scheduled" or not card.get("id"):
        return
    meta = card.get("metadata") if isinstance(card.get("metadata"), Mapping) else {}
    if stamp.read(card, meta) is not None:
        return
    _stamp_landed(cli, str(card["id"]), res, kind="created", actor=actor)


def _create_stamp(status: str, parents: list[Any], actor_kind: str = "created") -> dict[str, Any]:
    """Creation metadata carrying the deadline for the status the card lands in, in the create request itself.
    The control plane lands a ready/todo card with open parents as ``blocked``/``dependency`` (blocked_at = now);
    if every parent is already done it lands ``ready`` and the census ignores the mismatched stamp. A blocked create
    the control plane turns into a timed ``scheduled`` park is restamped from its reply by ``_stamp_created``."""
    from hermes_cli import aurora_actionability_stamp as stamp
    landing = "blocked" if status == "blocked" or (parents and status in ("ready", "todo")) else status
    rec = stamp.policy(landing, kind=actor_kind, now=int(datetime.now(UTC).timestamp()),
                       parents=bool(parents) and status != "blocked")
    return {stamp.KEY: rec} if rec else {}


def _stamp_link(cli: AuroraKanbanClient, tid: str, res: Any, *, actor: str) -> None:
    """A link that moved the dependent card into blocked/dependency stamps that new park once. A card the link did
    not move (already blocked, running, scheduled) keeps its own park's deadline: nothing is renewed here."""
    from hermes_cli import aurora_actionability_stamp as stamp
    card = (res or {}).get("card") if isinstance(res, Mapping) else None
    if not isinstance(card, Mapping) or card.get("status") != "blocked" or card.get("block_kind") != "dependency":
        return
    now = int(datetime.now(UTC).timestamp())
    blocked_at = stamp.epoch(card.get("blocked_at"))
    if not blocked_at or blocked_at < now - stamp.BLOCK_SLACK_S:
        return
    meta = card.get("metadata") if isinstance(card.get("metadata"), Mapping) else {}
    if stamp.read(card, meta) is not None:
        return
    stamp.stamp(cli, tid, "blocked", kind="linked", actor=actor, now=blocked_at, parents=True,
                expected_version=card.get("version"))


def _cli_schedule(args: Any, cli: AuroraKanbanClient, as_json: bool) -> int | None:
    ak = _ak()
    tid = str(getattr(args, "task_id", None) or getattr(args, "id", "") or "").strip()
    if not tid:
        return None
    raw_reason = getattr(args, "reason", None) or getattr(args, "note", None)
    reason = _join_text_arg(raw_reason) if raw_reason else ""
    wake_check = str(getattr(args, "wake_check", None) or getattr(args, "check", None) or "").strip()
    wake_every = getattr(args, "every", None) or getattr(args, "wake_every", None)
    until = str(getattr(args, "until", None) or getattr(args, "scheduled_until", None) or "").strip()
    try:
        awaiting = ak._normalize_awaiting(getattr(args, "awaiting", None), getattr(args, "awaiting_why", None))
    except ak.AuroraKanbanError as exc:
        print(f"kanban schedule: {exc}", file=sys.stderr)
        return 2
    fields = _schedule_fields(
        reason=reason, wake_check=wake_check, wake_every=wake_every, until=until,
        awaiting=awaiting, awaiting_why=getattr(args, "awaiting_why", None),
        check_every=getattr(args, "check_every", None), clock_only=bool(getattr(args, "clock_only", False)),
    )
    res = ak.patch_card(tid, fields, actor="cli", client=cli)
    if reason:
        ak.post_card_comment(tid, f"Scheduled: {reason}", author="cli", client=cli)
    if as_json:
        print(json.dumps(res, indent=2))
    else:
        print(f"Scheduled {tid} (aurora)")
    return 0


def _cli_wait_check(args: Any, cli: AuroraKanbanClient, as_json: bool) -> int | None:
    ak = _ak()
    target_id = str(
        getattr(args, "target_id", None)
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
    raw_from = getattr(args, "from_status", None) or getattr(args, "from", None)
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
        ("assignee", "assignee"),
        ("model", "model_override"),
        ("provider", "provider_override"),
        ("reasoning_effort", "reasoning_effort"),
        ("branch", "branch_name"),
    ):
        val = getattr(args, attr, None)
        if val is not None:
            fields[dst] = val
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


_CLI_HANDLERS: dict[str, Callable[[Any, AuroraKanbanClient, bool], int | None]] = {
    "list": _cli_list,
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
    """Handle ``hermes kanban`` CLI verbs directly against Aurora when ``HERMES_AURORA_KANBAN=1``.

    Returns an integer shell exit code when handled, or ``None`` to fall through to SQLite CLI.
    """
    ak = _ak()
    if not ak.is_enabled():
        return None
    handler = _CLI_HANDLERS.get(action)
    if handler is None:
        return None
    cli = client or ak.AuroraKanbanClient()
    as_json = bool(getattr(args, "json", False))
    try:
        return handler(args, cli, as_json)
    except ak.AuroraKanbanError:
        return None


# --- Tool dispatch handlers --------------------------------------------------


def _tool_list(
    a: dict[str, Any],
    *,
    cli: AuroraKanbanClient,
    tid: str,
    default_tid: str,
    actor: str,
    src_env: Mapping[str, str],
) -> str:
    ak = _ak()
    status = a.get("status")
    lane = a.get("board") or a.get("tenant")
    if lane == "default":
        lane = None
    limit = int(a.get("limit") or 50)
    include_terminal = bool(a.get("include_terminal") or a.get("all") or status in ak.TERMINAL_STATUSES)
    cards = cli.list_cards(
        status=str(status) if status else None,
        lane=str(lane) if lane else None,
        owning_session_id=str(a["session_id"]) if a.get("session_id") else None,
        include_terminal=include_terminal,
        limit=max(1, min(limit, 500)),
    )
    return json.dumps({"ok": True, "source": "aurora", "tasks": [ak.translate_card(c) for c in cards]})


def _tool_show(
    a: dict[str, Any],
    *,
    cli: AuroraKanbanClient,
    tid: str,
    default_tid: str,
    actor: str,
    src_env: Mapping[str, str],
) -> str:
    ak = _ak()
    if not tid:
        return json.dumps({"ok": False, "error": "task_id is required"})
    detail = ak.get_card_detail(tid, client=cli)
    return json.dumps({"ok": True, **detail})


def _tool_create(
    a: dict[str, Any],
    *,
    cli: AuroraKanbanClient,
    tid: str,
    default_tid: str,
    actor: str,
    src_env: Mapping[str, str],
) -> str:
    ak = _ak()
    title = str(a.get("title") or "").strip()
    if not title:
        return json.dumps({"ok": False, "error": "title is required"})
    caps = ak._parse_caps_arg(a.get("runs_on")) or ak._parse_caps_arg(a.get("requires"))
    skills = ak._parse_caps_arg(a.get("skills"))
    parents = list(a.get("parents") or a.get("depends_on") or ())
    lane = str(a.get("board") or a.get("tenant") or "default").strip() or "default"
    raw_st = a.get("status") or a.get("initial_status")
    if a.get("triage"):
        status = "triage"
    elif raw_st in (None, "", "running"):
        status = "ready"
    else:
        status = str(raw_st)
    owning_sid = ak._resolve_create_owning_session(
        a.get("session_id"),
        default_tid=default_tid,
        src_env=src_env,
        client=cli,
    )
    create_hr = ak._parse_human_request_arg(a.get("human_request"))
    create_meta = dict(a.get("metadata") or {}) if isinstance(a.get("metadata"), Mapping) else {}
    if create_hr is not None:
        create_meta["human_request"] = create_hr
    create_meta.update(_create_stamp(status, parents))
    create_choices = ak._extract_choices_from_hr(a.get("choices") or a.get("blocking_choices"), create_hr)
    create_bk: str | None = None
    create_bq: str | None = None
    if status == "blocked":
        create_bk = str(a.get("block_kind") or a.get("kind") or ("needs_input" if create_hr else "human")).strip()
        hr_q = str(create_hr.get("action") or create_hr.get("question") or "").strip() if create_hr else ""
        create_bq = str(a.get("blocking_question") or a.get("reason") or hr_q or title).strip()
    res = ak.create_card_from_fields(
        title=title,
        body=str(a.get("body") or ""),
        lane=lane,
        status=status,
        priority=int(a.get("priority") or 0),
        created_by=str(a.get("created_by") or actor),
        assignee=a.get("assignee"),
        required_capabilities=caps,
        skills=skills,
        model_override=a.get("model_override") or a.get("model"),
        provider_override=a.get("provider_override") or a.get("provider"),
        reasoning_effort=a.get("reasoning_effort"),
        workspace_kind=str(a.get("workspace_kind") or a.get("workspace") or "scratch"),
        branch_name=a.get("branch_name") or a.get("branch"),
        owning_session_id=owning_sid,
        depends_on=parents,
        idempotency_key=a.get("idempotency_key"),
        block_kind=create_bk,
        blocking_question=create_bq,
        blocking_choices=create_choices or None,
        human_request=create_hr,
        metadata=create_meta or None,
        client=cli,
    )
    _stamp_created(cli, res, actor=actor)
    return json.dumps({"ok": True, "task_id": res["card"]["id"], **res})


def _tool_comment(
    a: dict[str, Any],
    *,
    cli: AuroraKanbanClient,
    tid: str,
    default_tid: str,
    actor: str,
    src_env: Mapping[str, str],
) -> str:
    ak = _ak()
    body = str(a.get("body") or a.get("message") or "").strip()
    if not tid or not body:
        return json.dumps({"ok": False, "error": "task_id and body are required"})
    res = ak.post_card_comment(tid, body, author=actor, client=cli)
    return json.dumps({"ok": True, "task_id": tid, **res})


# Lease attestation of a card's metadata.completion. Must match hermes-core-wt-land's
# AURORA_COMPLETION_MARK and aurora_completion_digest byte for byte.
COMPLETION_MARK = "completion-sha256="


def completion_digest(md: dict[str, Any]) -> str:
    canon = json.dumps(md, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(canon.encode("utf-8")).hexdigest()


def _record_leased_completion_metadata(
    tid: str,
    run_id: str,
    completion_md: dict[str, Any],
    actor: str,
    cli: AuroraKanbanClient,
) -> str | None:
    """Persist metadata.completion before lease completion; returns JSON error string on failure."""
    ak = _ak()
    try:
        current = cli.get_card(tid).get("card") or {}
        merged = dict(current.get("metadata") or {}) if isinstance(current.get("metadata"), dict) else {}
        merged["completion"] = {"run_id": run_id, "metadata": dict(completion_md)}
        ak.patch_card(tid, {"metadata": merged}, actor=actor, client=cli)
        return None
    except ak.AuroraKanbanError as exc:
        return json.dumps({
            "ok": False,
            "source": "aurora",
            "task_id": tid,
            "error": f"completion metadata not recorded: {exc}",
            "status": exc.status,
        })


def _tool_complete(
    a: dict[str, Any],
    *,
    cli: AuroraKanbanClient,
    tid: str,
    default_tid: str,
    actor: str,
    src_env: Mapping[str, str],
) -> str:
    ak = _ak()
    if not tid:
        return json.dumps({"ok": False, "error": "task_id is required"})
    summary = str(a.get("result") or a.get("summary") or "Completed").strip()
    run_id = str(src_env.get("HERMES_CONTROL_PLANE_RUN_ID") or "").strip()
    lease_tok = str(src_env.get("HERMES_CONTROL_PLANE_LEASE_TOKEN") or "").strip()
    completion_md = a.get("metadata")
    if completion_md is not None and not isinstance(completion_md, dict):
        return json.dumps({"ok": False, "source": "aurora", "error": "metadata must be an object"})
    leased = bool(run_id and lease_tok and tid == default_tid)
    unrecorded: str | None = None
    if completion_md and not leased:
        # Only a run completing its own lease records completion metadata (a review's verdict); an unleased
        # caller must neither create one nor overwrite a run's real record.
        unrecorded = "completion metadata not recorded: only the card's own leased run records it"
    elif completion_md:
        # Aurora's lease completion carries no metadata, so completion metadata lives in the card's
        # metadata.completion = {"run_id": <this lease's run>, "metadata"} and is attested by the
        # lease completion summary prefix completion-sha256=<sha256(canonical JSON)>.
        err = _record_leased_completion_metadata(tid, run_id, completion_md, actor, cli)
        if err is not None:
            return err
    if leased:
        lease_summary = f"{COMPLETION_MARK}{completion_digest(completion_md)} {summary}" if completion_md else summary
        # Fenced by the lease: any rejection (409 stale lease, 4xx, transport error) propagates as an
        # error result (try_tool_dispatch). Never fall back to an unfenced PATCH: a worker that lost its
        # lease must not complete its replacement's card.
        resp = cli._request(
            "POST",
            f"/v1/leases/{urllib.parse.quote(run_id, safe='')}/complete",
            body={"lease_token": lease_tok, "summary": lease_summary[:240], "result": summary, "next_status": "done"},
        )
        return json.dumps({"ok": True, "source": "aurora", "task_id": tid, **resp})
    res = ak.patch_card(tid, {"status": "done", "result": summary}, actor=actor, client=cli)
    if unrecorded:
        res = {**res, "warning": unrecorded}
    return json.dumps({"task_id": tid, **res})


def _tool_block(
    a: dict[str, Any],
    *,
    cli: AuroraKanbanClient,
    tid: str,
    default_tid: str,
    actor: str,
    src_env: Mapping[str, str],
) -> str:
    ak = _ak()
    if not tid:
        return json.dumps({"ok": False, "error": "task_id is required"})
    hr = ak._parse_human_request_arg(a.get("human_request"))
    hr_action = str(hr.get("action") or hr.get("question") or "").strip() if hr else ""
    question = str(a.get("reason") or a.get("question") or hr_action or "Blocked").strip()
    choices = ak._extract_choices_from_hr(a.get("choices"), hr)
    block_kind = str(a.get("block_kind") or a.get("kind") or "human")
    if block_kind == "human" and ak._SCHEDULED_UNTIL_RE.search(question):
        block_kind = "time"
    run_id = str(src_env.get("HERMES_CONTROL_PLANE_RUN_ID") or "").strip()
    lease_tok = str(src_env.get("HERMES_CONTROL_PLANE_LEASE_TOKEN") or "").strip()
    if run_id and lease_tok and tid == default_tid:
        # Lease rejections propagate (see _tool_complete): no unfenced PATCH fallback.
        block_body: dict[str, Any] = {
            "lease_token": lease_tok,
            "block_kind": block_kind,
            "question": question,
            "choices": choices,
        }
        if hr is not None:
            block_body["human_request"] = hr
        resp = cli._request(
            "POST",
            f"/v1/leases/{urllib.parse.quote(run_id, safe='')}/block",
            body=block_body,
        )
        _stamp_landed(cli, tid, resp, kind="blocked", actor=actor)
        return json.dumps({"ok": True, "source": "aurora", "task_id": tid, **resp})
    patch_fields: dict[str, Any] = {
        "status": "blocked",
        "block_kind": block_kind,
        "blocking_question": question,
    }
    if choices:
        patch_fields["blocking_choices"] = choices
    if hr is not None:
        patch_fields["human_request"] = hr
    res = ak.patch_card(tid, patch_fields, actor=actor, client=cli)
    _stamp_landed(cli, tid, res, kind="blocked", actor=actor)
    return json.dumps({"task_id": tid, **res})


def _tool_schedule(
    a: dict[str, Any],
    *,
    cli: AuroraKanbanClient,
    tid: str,
    default_tid: str,
    actor: str,
    src_env: Mapping[str, str],
) -> str:
    ak = _ak()
    if not tid:
        return json.dumps({"ok": False, "error": "task_id is required"})
    reason = str(a.get("reason") or a.get("note") or "").strip()
    wake_check = str(a.get("wake_check") or a.get("check_cmd") or a.get("check") or "").strip()
    wake_every = a.get("wake_every") or a.get("every") or a.get("wake_every_seconds")
    until = str(a.get("until") or a.get("scheduled_until") or "").strip()
    awaiting = ak._normalize_awaiting(a.get("awaiting"), a.get("awaiting_why"))  # AuroraKanbanError -> error result
    fields = _schedule_fields(
        reason=reason, wake_check=wake_check, wake_every=wake_every, until=until,
        awaiting=awaiting, awaiting_why=a.get("awaiting_why"),
        check_every=a.get("check_every"), clock_only=a.get("clock_only") is True,
    )
    res = ak.patch_card(tid, fields, actor=actor, client=cli)
    if reason:
        try:
            ak.post_card_comment(tid, f"Scheduled: {reason}", author=actor, client=cli)
        except ak.AuroraKanbanError:
            _log.debug("aurora_kanban: schedule comment failed for %s", tid, exc_info=True)
    return json.dumps({"task_id": tid, **res})


_CONTINUE_MAX_RESUME_S = 86400
_CONTINUE_UNPROBED_MAX_S = 7200


def _continue_args(a: Mapping[str, Any]) -> tuple[str, int, str, int | None, Any] | str:
    """Validate ``kanban_continue`` args: (checkpoint, resume_after_s, wake_check, check_every, awaiting) or an error."""
    checkpoint = str(a.get("checkpoint") or a.get("summary") or "").strip()
    if not checkpoint:
        return ("checkpoint is required — write what is done, current state, next steps and background jobs to "
                "re-adopt so the next run can resume")
    raw_after = a.get("resume_after_seconds", 0)
    if raw_after is not None and (isinstance(raw_after, bool) or not isinstance(raw_after, (int, float))):
        return "resume_after_seconds must be an integer number of seconds"
    after = int(raw_after or 0)
    if after < 0 or after > _CONTINUE_MAX_RESUME_S:
        return f"resume_after_seconds must be between 0 and {_CONTINUE_MAX_RESUME_S}"
    wake_check = str(a.get("wake_check") or "").strip()
    if after > _CONTINUE_UNPROBED_MAX_S and not wake_check and not a.get("clock_only"):
        return (f"resume_after_seconds over {_CONTINUE_UNPROBED_MAX_S} needs wake_check (or clock_only for a pure "
                "time wait)")
    if a.get("clock_only") is not None and not isinstance(a.get("clock_only"), bool):
        return "clock_only must be true or false"
    check_every: int | None = None
    if a.get("check_every") is not None:
        raw_every = a["check_every"]
        if isinstance(raw_every, bool) or not isinstance(raw_every, int):
            return "check_every must be an integer number of seconds"
        check_every = max(120, min(raw_every, 21600))
    return checkpoint, after, wake_check, check_every, a.get("awaiting")


def _continue_refusal(tid: str, default_tid: str, run_id: str, cli: AuroraKanbanClient) -> str | None:
    """The reason ``kanban_continue`` must change nothing, or None when this run holds ``tid``."""
    if not tid:
        return "task_id is required"
    if default_tid and tid != default_tid:
        return f"kanban_continue only ends this worker's own run ({default_tid}), not {tid}"
    if not run_id:
        # continue is a run-lifecycle verb: without a run to end it would just reopen the card (even a done one).
        return ("kanban_continue ends a worker run; no HERMES_CONTROL_PLANE_RUN_ID is set, so there is no run to "
                "checkpoint. Use kanban_schedule or kanban_move instead; nothing was changed")
    # Fence: never re-queue or park a card that is not running under this run (done, reclaimed, moved by a human).
    card = (cli.get_card(tid) or {}).get("card") or {}
    current = str(card.get("current_run_id") or "").strip()
    if card.get("status") != "running" or current != run_id:
        return (f"run {run_id} no longer holds {tid} (status={card.get('status')!r}, "
                f"current_run_id={current or None!r}); nothing was changed")
    return None


def _tool_continue(
    a: dict[str, Any],
    *,
    cli: AuroraKanbanClient,
    tid: str,
    default_tid: str,
    actor: str,
    src_env: Mapping[str, str],
) -> str:
    """Checkpoint and end this worker's run WITHOUT completing the card (t_f340702dd43c48b8).

    Moving a leased card off ``running`` releases its Aurora run, so the worker daemon's exit-0 fallback
    ``/complete next_status=done`` gets 409 ``run_not_running`` and can no longer mark the unfinished card done.
    Immediate: the card goes back to ``ready``. ``resume_after_seconds``/``wake_check``: it is parked through
    ``/v1/cards/{id}/schedule`` (scheduled_until, wake_check, wake_every_seconds), which also releases the run.
    The lease's own ``/complete`` accepts only ``next_status=done``, so it cannot be used here.
    """
    ak = _ak()
    parsed = _continue_args(a)
    if isinstance(parsed, str):
        return json.dumps({"ok": False, "source": "aurora", "error": parsed})
    checkpoint, after, wake_check, check_every, awaiting = parsed
    run_id = str(src_env.get("HERMES_CONTROL_PLANE_RUN_ID") or "").strip()
    refusal = _continue_refusal(tid, default_tid, run_id, cli)
    if refusal is not None:
        return json.dumps({"ok": False, "source": "aurora", "task_id": tid or None, "error": refusal})
    now = datetime.now(UTC)
    continuation: dict[str, Any] = {"run_id": run_id, "at": now.isoformat(), "resume_after_seconds": after}
    if isinstance(a.get("metadata"), Mapping):
        continuation["metadata"] = dict(a["metadata"])
    if awaiting is not None:
        continuation["awaiting"] = awaiting
    ak.post_card_comment(tid, f"Continue checkpoint (run {run_id}):\n\n{checkpoint}", author=actor, client=cli)
    parked = bool(after or wake_check)
    wake_at: str | None = None
    if parked:
        payload: dict[str, Any] = {
            "actor": actor,
            "schedule_reason": f"kanban_continue: {checkpoint.splitlines()[0][:200]}",
            "metadata": {
                "continuation": continuation,
                "awaiting": dict(awaiting) if isinstance(awaiting, Mapping) and awaiting else None,
                "clock_only": False,
            },
        }
        from hermes_cli import aurora_actionability_stamp as stamp
        # A probe-only park still gets an honored clock: the fixed 24 h backstop (t_98fddbcad25344d6).
        wake_at = (now + timedelta(seconds=after)).strftime("%Y-%m-%dT%H:%M:%SZ") if after else \
            stamp.wake_backstop("", now=int(now.timestamp()))
        payload["scheduled_until"] = wake_at
        payload["metadata"].update({
            "scheduled_until": wake_at,
            stamp.KEY: stamp.policy("scheduled", kind="continued", now=int(now.timestamp()),
                                    wake_at=stamp.epoch(wake_at)),
        })
        if wake_check:
            sched_meta = ak._build_schedule_metadata(wake_check=wake_check)
            payload["wake_check"] = wake_check
            payload["wake_every_seconds"] = check_every or 900
            if sched_meta.get("wake_on_card"):
                payload["wake_on_card"] = sched_meta["wake_on_card"]
        # Wake, deadline and continuation commit together before the run is released. No post-release write may
        # overwrite a newer owner's park if this request's response is delayed.
        res = cli._request("POST", f"/v1/cards/{urllib.parse.quote(tid, safe='')}/schedule", body=payload)
    else:
        res = cli.update_card(tid, {"status": "ready", "actor": actor, "metadata": {"continuation": continuation}})
    status = str(((res or {}).get("card") or {}).get("status") or ("scheduled" if parked else "ready"))
    when = f" after {after}s" if after else " when its wake_check passes" if wake_check else " now"
    note = (f"Checkpoint saved; a fresh run will resume this card{when}. "
            "End your turn with a one-line reply; do not call more tools.")
    return json.dumps({"ok": True, "source": "aurora", "task_id": tid, "status": status,
                       "continuation": continuation, "wake_at": wake_at, "next": note})


def _tool_move(
    a: dict[str, Any],
    *,
    cli: AuroraKanbanClient,
    tid: str,
    default_tid: str,
    actor: str,
    src_env: Mapping[str, str],
) -> str:
    ak = _ak()
    new_st = str(a.get("status") or a.get("to") or "").strip()
    if not tid or not new_st:
        return json.dumps({"ok": False, "error": "task_id and status are required"})
    res = ak.patch_card(tid, {"status": new_st}, actor=actor, client=cli)
    return json.dumps({"task_id": tid, **res})


def _tool_link(
    a: dict[str, Any],
    *,
    cli: AuroraKanbanClient,
    tid: str,
    default_tid: str,
    actor: str,
    src_env: Mapping[str, str],
) -> str:
    ak = _ak()
    parent_id = str(a.get("parent_id") or a.get("parent") or tid).strip()
    child_id = str(a.get("child_id") or a.get("child") or "").strip()
    if not parent_id or not child_id:
        return json.dumps({"ok": False, "error": "parent_id and child_id are required"})
    res = ak.link_cards(parent_id, child_id, client=cli)
    _stamp_link(cli, child_id, res, actor=actor)
    return json.dumps(res)


def _tool_unlink(
    a: dict[str, Any],
    *,
    cli: AuroraKanbanClient,
    tid: str,
    default_tid: str,
    actor: str,
    src_env: Mapping[str, str],
) -> str:
    ak = _ak()
    parent_id = str(a.get("parent_id") or a.get("parent") or tid).strip()
    child_id = str(a.get("child_id") or a.get("child") or "").strip()
    if not parent_id or not child_id:
        return json.dumps({"ok": False, "error": "parent_id and child_id are required"})
    return json.dumps(ak.unlink_cards(parent_id, child_id, client=cli))


def _make_tool_card_action(action: str) -> Callable[..., str]:
    def _handler(
        a: dict[str, Any],
        *,
        cli: AuroraKanbanClient,
        tid: str,
        default_tid: str,
        actor: str,
        src_env: Mapping[str, str],
    ) -> str:
        ak = _ak()
        if not tid:
            return json.dumps({"ok": False, "error": "task_id is required"})
        note = a.get("reason") or a.get("note")
        res = ak.perform_card_action(tid, action, actor=actor, note=str(note) if note else None, client=cli)
        return json.dumps({"ok": True, "source": "aurora", "task_id": tid, **res})

    return _handler


def _tool_heartbeat(
    a: dict[str, Any],
    *,
    cli: AuroraKanbanClient,
    tid: str,
    default_tid: str,
    actor: str,
    src_env: Mapping[str, str],
) -> str:
    run_id = str(src_env.get("HERMES_CONTROL_PLANE_RUN_ID") or "").strip()
    lease_tok = str(src_env.get("HERMES_CONTROL_PLANE_LEASE_TOKEN") or "").strip()
    if run_id and lease_tok:
        resp = cli._request(
            "POST",
            f"/v1/leases/{urllib.parse.quote(run_id, safe='')}/heartbeat",
            body={"lease_token": lease_tok, "lease_ttl_seconds": 90},
        )
        return json.dumps({"ok": True, "source": "aurora", **resp})
    return json.dumps({"ok": True, "source": "aurora", "noop": True})


_TOOL_HANDLERS: dict[str, Callable[..., str]] = {
    "kanban_list": _tool_list,
    "kanban_show": _tool_show,
    "kanban_create": _tool_create,
    "kanban_comment": _tool_comment,
    "kanban_complete": _tool_complete,
    "kanban_block": _tool_block,
    "kanban_schedule": _tool_schedule,
    "kanban_continue": _tool_continue,
    "kanban_move": _tool_move,
    "kanban_link": _tool_link,
    "kanban_unlink": _tool_unlink,
    "kanban_archive": _make_tool_card_action("archive"),
    "kanban_unblock": _make_tool_card_action("unblock"),
    "kanban_heartbeat": _tool_heartbeat,
}


def try_tool_dispatch(
    tool_name: str,
    args: Mapping[str, Any],
    *,
    client: AuroraKanbanClient | None = None,
    env: Mapping[str, str] | None = None,
    **extra_kw: Any,
) -> str | None:
    """Route agent ``tools/kanban_tools.py`` calls directly to Aurora `:8780` when ``HERMES_AURORA_KANBAN=1``.

    Returns a JSON string response when handled (zero ``kanban.db`` opens), or ``None`` if disabled/unsupported.
    """
    ak = _ak()
    src_env = os.environ if env is None else env
    if not ak.is_enabled(src_env):
        return None
    handler = _TOOL_HANDLERS.get(tool_name)
    if handler is None:
        return None

    cli = client or ak.AuroraKanbanClient(env=src_env)
    a = dict(args or {})
    default_tid = str(src_env.get("HERMES_CONTROL_PLANE_CARD_ID") or src_env.get("HERMES_KANBAN_TASK") or "").strip()
    tid = str(a.get("task_id") or a.get("id") or default_tid).strip()
    actor = str(a.get("author") or src_env.get("HERMES_PROFILE") or "agent").strip() or "agent"

    if tool_name == "kanban_create":
        origin_intent = extra_kw.get("origin_intent")
        selfwork_intent = extra_kw.get("selfwork_intent")
        if origin_intent is not None:
            # Legacy SQLite origin-create / origin-bound selfwork-create cannot complete the
            # SQLite origin_creation_intents -> origin-bind handshake under Aurora primary.
            # Return a terminal no-write refusal so hermes-mail stops replaying instead of
            # spawning duplicate Aurora cards every poll cycle.
            return json.dumps({
                "ok": False,
                "created": False,
                "status": "rejected",
                "code": "origin_aurora_primary_retired",
                "handoff_complete": False,
                "error": (
                    "Legacy SQLite origin/selfwork courier is retired under Aurora primary; "
                    "create cards directly via Aurora."
                ),
            })
        if isinstance(selfwork_intent, Mapping):
            req_id = str(selfwork_intent.get("request_id") or "").strip()
            if req_id and not a.get("idempotency_key"):
                a["idempotency_key"] = req_id
            sender = str(selfwork_intent.get("sender") or "").strip()
            if sender and not a.get("created_by"):
                a["created_by"] = sender
            try:
                raw_out = handler(a, cli=cli, tid=tid, default_tid=default_tid, actor=actor, src_env=src_env)
            except ak.AuroraKanbanError as exc:
                return json.dumps({"ok": False, "source": "aurora", "error": str(exc), "status": exc.status})
            try:
                parsed = json.loads(raw_out)
            except ValueError:
                return raw_out
            if isinstance(parsed, dict) and parsed.get("ok") and parsed.get("task_id"):
                parsed["created"] = True
                parsed["disposition"] = "create"
                parsed["ownership_pending"] = False
                parsed["code"] = "self_work_accepted"
                parsed["handoff_complete"] = True
                if req_id:
                    parsed["request_id"] = req_id
                return json.dumps(parsed)
            return raw_out

    try:
        return handler(a, cli=cli, tid=tid, default_tid=default_tid, actor=actor, src_env=src_env)
    except ak.AuroraKanbanError as exc:
        return json.dumps({"ok": False, "source": "aurora", "error": str(exc), "status": exc.status})
