"""Aurora Kanban CLI dispatcher and backward-compatible tool-dispatch facade.

Topical sibling of ``hermes_cli.aurora_kanban`` — re-exported from ``aurora_kanban``
for full backward compatibility. Agent tool dispatch lives in
:mod:`hermes_cli.kanban_aurora_tools` so there is one canonical tool dispatcher.
"""
from __future__ import annotations

from datetime import UTC, datetime
import json
import os
import sys
import urllib.parse
from typing import TYPE_CHECKING, Any, Callable

from hermes_cli import aurora_env, control_plane
from hermes_cli.aurora_kanban_common import (
    create_stamp as _create_stamp,
    stamp_created as _stamp_created,
    stamp_landed as _stamp_landed,
    stamp_link as _stamp_link,
)

if TYPE_CHECKING:
    from hermes_cli.aurora_kanban import AuroraKanbanClient

_STATUS_ORDER = ("running", "ready", "todo", "blocked", "review", "triage", "scheduled", "done", "archived")
_STATUS_RANK = {status: idx for idx, status in enumerate(_STATUS_ORDER)}


def _ak():
    from hermes_cli import aurora_kanban

    return aurora_kanban


def _join_text_arg(raw: Any, default: str = "") -> str:
    if isinstance(raw, (list, tuple)):
        return " ".join(str(x) for x in raw).strip() or default
    return str(raw or "").strip() or default


def _cli_actor(args: Any, *, default: str = "cli") -> str:
    for attr in ("author", "created_by"):
        value = getattr(args, attr, None)
        if value:
            return str(value)
    return default


def _collect_cli_task_ids(args: Any) -> list[str]:
    tids: list[str] = []
    raw_ids = getattr(args, "task_ids", None)
    if isinstance(raw_ids, (list, tuple)):
        tids.extend(str(x).strip() for x in raw_ids if str(x).strip())
    single = str(getattr(args, "task_id", None) or getattr(args, "id", "") or "").strip()
    if single and single not in tids:
        tids.insert(0, single)
    extra_ids = getattr(args, "ids", None)
    if isinstance(extra_ids, (list, tuple)):
        for x in extra_ids:
            sx = str(x).strip()
            if sx and sx not in tids:
                tids.append(sx)
    return tids


def _cli_err(message: str, code: int = 2) -> int:
    print(message, file=sys.stderr)
    return code


def _cli_list(args: Any, cli: AuroraKanbanClient, as_json: bool) -> int:
    ak = _ak()
    status = getattr(args, "status", None)
    lane = getattr(args, "board", None)
    if lane == "default":
        lane = None
    include_archived = bool(getattr(args, "archived", False))
    include_terminal = bool(getattr(args, "all", False) or include_archived or status in ak.TERMINAL_STATUSES)
    cards = cli.list_cards(
        status=status,
        lane=lane,
        owning_session_id=getattr(args, "session", None),
        include_terminal=include_terminal,
        include_archived=include_archived,
        limit=500,
    )
    assignee = getattr(args, "assignee", None)
    if assignee:
        cards = [c for c in cards if c.get("assignee") == assignee]
    cards.sort(key=lambda c: (_STATUS_RANK.get(str(c.get("status")), 99), -int(c.get("priority") or 0)))
    if as_json:
        print(json.dumps([ak.translate_card(c) for c in cards], indent=2))
    else:
        print(f"Board: {lane or 'default'} (source: aurora, {len(cards)} cards)")
        for c in cards:
            print(f"▶ {c['id']}  {c.get('status') or ''!s:9s}  {c.get('lane') or 'default'!s:10s}  {c.get('title', '')}")
    return 0


def _cli_show(args: Any, cli: AuroraKanbanClient, as_json: bool) -> int:
    ak = _ak()
    tid = str(getattr(args, "task_id", None) or getattr(args, "id", "") or "").strip()
    if not tid:
        return _cli_err("kanban show: task_id is required")
    detail = ak.get_card_detail(tid, client=cli)
    if as_json:
        print(json.dumps(detail, indent=2))
        return 0
    t = detail["task"]
    print(f"{t['id']}  [{t['status']}]  ({t.get('lane', 'default')}) — {t['title']}")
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


def _cli_create(args: Any, cli: AuroraKanbanClient, as_json: bool) -> int:
    ak = _ak()
    title = str(getattr(args, "title", "") or "").strip()
    if not title:
        return _cli_err("kanban create: title is required")
    if getattr(args, "card_kind", None) and (
        getattr(args, "goal_mode", False) or getattr(args, "goal_max_turns", None) is not None
        or getattr(args, "session_id", None)
    ):
        return _cli_err("typed intake does not accept goal or session execution overrides")
    from hermes_cli.kanban_cli_body import read_body

    body_in, body_error = read_body(args)
    if body_error:
        return _cli_err(body_error)
    # Stdin is now drained: hand any read body back to args before calling Aurora.
    args.body, args.body_file = body_in, None
    body = str(body_in or "")
    project_id = getattr(args, "project", None) or getattr(args, "project_id", None)
    lane = ak.resolve_create_lane(
        lane=getattr(args, "lane", None),
        board=getattr(args, "board", None),
        project=project_id,
        tenant=getattr(args, "tenant", None),
    )
    raw_st = getattr(args, "status", None) or getattr(args, "initial_status", None)
    if getattr(args, "triage", False):
        status = "triage"
    elif raw_st in (None, "", "running"):
        # kanban_parser defaults --initial-status="running" to mean "runnable" (ready for claim)
        status = "ready"
    else:
        status = str(raw_st)
    priority = int(getattr(args, "priority", 0) or 0)
    placement = ak._parse_caps_arg(getattr(args, "runs_on", None))
    requirements = ak._parse_caps_arg(getattr(args, "requires", None))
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
    from hermes_cli.kanban import _parse_duration

    try:
        max_runtime_seconds = _parse_duration(getattr(args, "max_runtime", None))
    except ValueError as exc:
        return _cli_err(f"kanban create: --max-runtime: {exc}")
    block_kind = None
    blocking_question = None
    if status == "blocked":
        block_kind = str(getattr(args, "block_kind", None) or ("needs_input" if hr else "human")).strip()
        hr_q = str(hr.get("action") or hr.get("question") or "").strip() if isinstance(hr, dict) else ""
        blocking_question = getattr(args, "blocking_question", None) or getattr(args, "reason", None) or hr_q or title
    extra_fields = {
        "tenant": getattr(args, "tenant", None),
        "project_id": getattr(args, "project", None) or getattr(args, "project_id", None),
        "completion_contract": getattr(args, "completion_contract", None),
        "max_runtime_seconds": max_runtime_seconds,
        "max_retries": getattr(args, "max_retries", None),
    }
    actor = _cli_actor(args)
    res = ak.create_card_from_fields(
        title=title,
        body=body,
        lane=lane,
        status=status,
        priority=priority,
        created_by=actor,
        assignee=getattr(args, "assignee", None),
        runs_on=placement,
        requires=requirements,
        skills=skills,
        model_override=getattr(args, "model_override", None) or getattr(args, "model", None),
        provider_override=getattr(args, "provider_override", None) or getattr(args, "provider", None),
        reasoning_effort=getattr(args, "reasoning_effort", None),
        workspace_kind=ws_kind,
        branch_name=getattr(args, "branch", None) or getattr(args, "branch_name", None),
        owning_session_id=owning_sid,
        depends_on=parents,
        idempotency_key=getattr(args, "idempotency_key", None),
        block_kind=block_kind,
        blocking_question=blocking_question,
        human_request=hr,
        metadata=_create_stamp(status, parents) or None,
        extra_fields=extra_fields,
        card_kind=getattr(args, "card_kind", None),
        repo=getattr(args, "repo", None),
        touch_paths=getattr(args, "touch_paths", None),
        confirm_distinct_from=ak._parse_caps_arg(getattr(args, "confirm_distinct_from", None)),
        coalesce_comment=getattr(args, "coalesce_comment", None),
        client=cli,
    )
    _stamp_created(cli, res, actor=actor)
    card_id = (res.get("card") or {}).get("id")
    if as_json:
        # Top-level ``id`` like the SQLite path's ``create --json``: hermes-hub reads it as the receipt's task id.
        print(json.dumps({"id": card_id, **res} if card_id else res, indent=2))
    else:
        print(f"{'Created' if res.get('created', True) else 'Coalesced into'} {card_id}")
    return 0


def _cli_comment(args: Any, cli: AuroraKanbanClient, as_json: bool) -> int:
    ak = _ak()
    tid = str(getattr(args, "task_id", None) or getattr(args, "id", "") or "").strip()
    raw_txt = getattr(args, "text", None) or getattr(args, "body", None) or getattr(args, "message", "")
    body = _join_text_arg(raw_txt)
    if not tid or not body:
        return _cli_err("kanban comment: task_id and comment text are required")
    max_len = getattr(args, "max_len", None)
    if max_len is not None:
        if int(max_len) < 1:
            return _cli_err("kanban comment: --max-len must be positive")
        body = body[: int(max_len)]
    res = ak.post_card_comment(tid, body, author=_cli_actor(args), client=cli)
    if as_json:
        print(json.dumps(res, indent=2))
    else:
        print(f"Commented on {tid} (aurora)")
    return 0


def _make_cli_card_action(action: str) -> Callable[[Any, AuroraKanbanClient, bool], int]:
    def _handler(args: Any, cli: AuroraKanbanClient, as_json: bool) -> int:
        ak = _ak()
        if action == "archive" and getattr(args, "purge_ids", None):
            return _cli_err("kanban: archive --rm is not available on the Aurora control plane", 1)
        tids = _collect_cli_task_ids(args)
        if not tids:
            return _cli_err(f"kanban {action}: no task id given")
        raw_note = getattr(args, "note", None) or getattr(args, "reason", None)
        note = _join_text_arg(raw_note) or None if raw_note else None
        results = [ak.perform_card_action(tid, action, actor=_cli_actor(args), note=note, client=cli) for tid in tids]
        if as_json:
            print(json.dumps({"ok": True, "source": "aurora", "results": results}, indent=2))
        else:
            for tid in tids:
                print(f"{action} OK on {tid} (aurora)")
        return 0

    return _handler


def _cli_move(args: Any, cli: AuroraKanbanClient, as_json: bool) -> int:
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
        fields["runs_on"] = caps
    if not tid or not fields:
        return _cli_err("kanban move: task_id and target status or capabilities are required")
    res = ak.patch_card(tid, fields, actor=_cli_actor(args), client=cli)
    if as_json:
        print(json.dumps(res, indent=2))
    else:
        print(f"Moved {tid} -> {fields} (aurora)")
    return 0


def _cli_complete(args: Any, cli: AuroraKanbanClient, as_json: bool) -> int:
    ak = _ak()
    tids = _collect_cli_task_ids(args)
    if not tids:
        return _cli_err("kanban complete: no task id given")
    summary = getattr(args, "result", None) or getattr(args, "summary", None) or getattr(args, "note", None) or "Completed via CLI"
    actor = _cli_actor(args)
    body: dict[str, Any] = {
        "actor": actor,
        "result": getattr(args, "result", None),
        "summary": str(summary),
    }
    if getattr(args, "note", None):
        body["note"] = args.note
    raw_metadata = getattr(args, "metadata", None)
    if raw_metadata:
        try:
            parsed_md = json.loads(raw_metadata) if isinstance(raw_metadata, str) else raw_metadata
        except ValueError as exc:
            return _cli_err(f"kanban complete: --metadata: {exc}")
        if not isinstance(parsed_md, dict):
            return _cli_err("kanban complete: --metadata must decode to a JSON object")
        body["metadata"] = parsed_md
    results = []
    for tid in tids:
        res = cli._request("POST", f"/v1/cards/{urllib.parse.quote(tid, safe='')}/complete", body=body)
        ak.invalidate_kanban_cache(tid)
        results.append(res)
    if as_json:
        print(json.dumps({"ok": True, "source": "aurora", "results": results}, indent=2))
    else:
        for tid in tids:
            print(f"Completed {tid} (aurora)")
    return 0


def _cli_block(args: Any, cli: AuroraKanbanClient, as_json: bool) -> int:
    ak = _ak()
    tid = str(getattr(args, "task_id", None) or getattr(args, "id", "") or "").strip()
    if not tid:
        return _cli_err("kanban block: task_id is required")
    raw_reason = getattr(args, "reason", None) or getattr(args, "question", None) or "Blocked via CLI"
    reason = _join_text_arg(raw_reason, default="Blocked via CLI")
    block_kind = str(getattr(args, "kind", None) or "human")
    fields: dict[str, Any] = {"status": "blocked", "block_kind": block_kind, "blocking_question": reason}
    hr = ak._parse_human_request_arg(getattr(args, "human_request", None))
    if hr is not None:
        fields["human_request"] = hr
    actor = _cli_actor(args)
    res = ak.patch_card(tid, fields, actor=actor, client=cli)
    _stamp_landed(cli, tid, res, kind="blocked", actor=actor)
    if as_json:
        print(json.dumps(res, indent=2))
    else:
        print(f"Blocked {tid} (aurora)")
    return 0


def _cli_schedule(args: Any, cli: AuroraKanbanClient, as_json: bool) -> int:
    from hermes_cli import aurora_actionability_stamp as stamp
    from hermes_cli.aurora_structural import (
        build_cp_wait_request_body,
        clean_wake_check,
        normalize_and_validate_wait,
        parse_iso_deadline,
        reject_ephemeral_wake_check,
    )

    ak = _ak()
    tid = str(getattr(args, "task_id", None) or getattr(args, "id", "") or "").strip()
    if not tid:
        return _cli_err("kanban schedule: task_id is required")
    raw_reason = getattr(args, "reason", None) or getattr(args, "note", None)
    reason = _join_text_arg(raw_reason) if raw_reason else ""
    wake_check = str(getattr(args, "wake_check", None) or getattr(args, "check", None) or "").strip()
    raw_every = (
        getattr(args, "check_every", None)
        if getattr(args, "check_every", None) is not None
        else getattr(args, "every", None)
        if getattr(args, "every", None) is not None
        else getattr(args, "wake_every", None)
    )
    until = str(
        getattr(args, "deadline_at", None)
        or getattr(args, "until", None)
        or getattr(args, "scheduled_until", None)
        or ""
    ).strip()
    if not until and reason:
        m_su = ak._SCHEDULED_UNTIL_RE.search(reason)
        if m_su:
            date_s, hhmm_s, sec_s, tz_s = (
                m_su.group(1),
                m_su.group(2),
                m_su.group(3) or "00",
                m_su.group(4) or "Z",
            )
            until = f"{date_s}T{hhmm_s}:{sec_s}{tz_s}"
    raw_awaiting = getattr(args, "awaiting", None)
    awaiting_why = getattr(args, "awaiting_why", None)
    clock_only = bool(getattr(args, "clock_only", False))
    actor = _cli_actor(args)
    try:
        awaiting = ak._normalize_awaiting(raw_awaiting, awaiting_why)
        eff_wc = clean_wake_check(wake_check)
        if eff_wc:
            reject_ephemeral_wake_check(eff_wc)
        normalized_wait = normalize_and_validate_wait(
            raw_wait=getattr(args, "wait", None),
            raw_awaiting=raw_awaiting,
            normalized_awaiting=awaiting,
            wake_check=eff_wc,
            until=until,
            clock_only=clock_only,
        )
        now_s = int(datetime.now(UTC).timestamp())
        deadline_at = (
            parse_iso_deadline(until, field_name="scheduled_until")
            if until
            else stamp.wake_backstop("", now=now_s)
        )
        eff_every: int | None = None
        if raw_every is not None:
            if isinstance(raw_every, bool):
                return _cli_err("kanban schedule: check_every must be an integer")
            eff_every = max(30, int(raw_every))
        deadline_rec = stamp.policy("scheduled", kind="scheduled", now=now_s, wake_at=stamp.epoch(deadline_at))
        extra_pred: dict[str, Any] = {
            "clock_only": bool(clock_only),
            "awaiting": dict(awaiting) if awaiting else None,
        }
        if awaiting_why and str(awaiting_why).strip():
            extra_pred["awaiting_why"] = str(awaiting_why).strip()[:600]
        if deadline_rec is not None:
            extra_pred[stamp.KEY] = deadline_rec
        wait_body = build_cp_wait_request_body(
            normalized_wait,
            deadline_at=deadline_at,
            check_every_seconds=eff_every,
            note=reason or None,
            replace_existing=True,
            wake_check=eff_wc,
            clock_only=clock_only,
            tid=tid,
            actor=actor,
            extra_predicate=extra_pred,
        )
    except (ak.AuroraKanbanError, control_plane.ControlPlaneError, ValueError) as exc:
        return _cli_err(f"kanban schedule: {exc}")
    res = cli.create_wait(tid, wait_body)
    if as_json:
        print(json.dumps(res, indent=2))
    else:
        print(f"Scheduled {tid} (aurora)")
    return 0


def _cli_wait_check(args: Any, cli: AuroraKanbanClient, as_json: bool) -> int:
    ak = _ak()
    target_id = str(
        getattr(args, "target_id", None)
        or getattr(args, "target", None)
        or getattr(args, "task_id", None)
        or getattr(args, "id", None)
        or ""
    ).strip()
    if not target_id:
        return _cli_err("kanban wait-check: target_id is required")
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


def _cli_wait_comment(args: Any, cli: AuroraKanbanClient, _as_json: bool) -> int:
    target_id = str(getattr(args, "task_id", None) or getattr(args, "id", None) or "").strip()
    if not target_id:
        return _cli_err("kanban wait-comment: task_id is required")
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


def _cli_edit(args: Any, cli: AuroraKanbanClient, as_json: bool) -> int:
    ak = _ak()
    tid = str(getattr(args, "task_id", None) or getattr(args, "id", "") or "").strip()
    if not tid:
        return _cli_err("kanban edit: task_id is required")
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
        fields["requires"] = ak._parse_caps_arg(raw_requires)
    if not fields:
        return _cli_err("kanban edit: no fields specified to update")
    res = ak.patch_card(tid, fields, actor=_cli_actor(args), client=cli)
    if as_json:
        print(json.dumps(res, indent=2))
    else:
        print(f"Updated {tid} (aurora)")
    return 0


def _cli_link(args: Any, cli: AuroraKanbanClient, as_json: bool) -> int:
    ak = _ak()
    parent_id = str(getattr(args, "parent_id", None) or getattr(args, "parent", "") or "").strip()
    child_id = str(getattr(args, "child_id", None) or getattr(args, "child", "") or "").strip()
    if not parent_id or not child_id:
        return _cli_err("kanban link: parent_id and child_id are required")
    res = ak.link_cards(parent_id, child_id, client=cli)
    _stamp_link(cli, child_id, res, actor=_cli_actor(args))
    if as_json:
        print(json.dumps(res, indent=2))
    else:
        print(f"Linked {parent_id} -> {child_id} (aurora)")
    return 0


def _cli_unlink(args: Any, cli: AuroraKanbanClient, as_json: bool) -> int:
    ak = _ak()
    parent_id = str(getattr(args, "parent_id", None) or getattr(args, "parent", "") or "").strip()
    child_id = str(getattr(args, "child_id", None) or getattr(args, "child", "") or "").strip()
    if not parent_id or not child_id:
        return _cli_err("kanban unlink: parent_id and child_id are required")
    res = ak.unlink_cards(
        parent_id, child_id, client=cli,
        justification=getattr(args, "justification", None),
        touch_paths=getattr(args, "touch_paths", None),
        expected_versions=getattr(args, "expected_versions", None),
    )
    if as_json:
        print(json.dumps(res, indent=2))
    else:
        print(f"Unlinked {parent_id} -/-> {child_id} (aurora)")
    return 0


def _cli_lanes(args: Any, cli: AuroraKanbanClient, as_json: bool) -> int:
    from hermes_cli.lanes.cli import dispatch

    result = dispatch(args, cli, as_json)
    if result is not None:
        return result
    return _cli_governors(args, cli, as_json)


def _cli_governors(_args: Any, cli: AuroraKanbanClient, as_json: bool) -> int:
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


def _cli_stats(args: Any, cli: AuroraKanbanClient, as_json: bool) -> int:
    from hermes_cli.kanban_quality.cli import stats
    return stats(args, cli, as_json)


def _cli_verdict(args: Any, cli: AuroraKanbanClient, as_json: bool) -> int:
    from hermes_cli.kanban_quality.cli import verdict
    return verdict(args, cli, as_json)


def _cli_origin(args: Any, cli: AuroraKanbanClient, as_json: bool) -> int:
    from hermes_cli.aurora_origin.owner import command
    return command(args, cli, as_json)


def _cli_notify(args: Any, cli: AuroraKanbanClient, as_json: bool) -> int:
    from hermes_cli.aurora_notifications.command import command
    return command(args, cli, as_json)


def _cli_origin_bind(args: Any, cli: AuroraKanbanClient, as_json: bool) -> int:
    from hermes_cli.aurora_origin.receiver import command
    return command(args, cli, as_json)


def _cli_stranded(args: Any, cli: AuroraKanbanClient, as_json: bool) -> int:
    from hermes_cli.stranded.cli import command
    return command(args, cli, as_json)


_CLI_HANDLERS: dict[str, Callable[[Any, AuroraKanbanClient, bool], int]] = {
    "notify-subscribe": _cli_notify,
    "notify-unsubscribe": _cli_notify,
    "stranded": _cli_stranded,
    "origin-create": _cli_origin,
    "origin-adopt": _cli_origin,
    "origin-bind": _cli_origin_bind,
    "stats": _cli_stats,
    "verdict": _cli_verdict,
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
    "lanes": _cli_lanes,
    "wait-check": _cli_wait_check,
    "wait-comment": _cli_wait_comment,
}


def try_cli_dispatch(action: str, args: Any, *, client: AuroraKanbanClient | None = None) -> int | None:
    """Handle ``hermes kanban`` CLI verbs directly against Aurora when Aurora is enabled.

    Returns an integer shell exit code when Aurora is active, or ``None`` when
    Aurora is unconfigured so callers can fall through to local SQLite CLI.
    """
    ak = _ak()
    if not (ak.is_enabled() or control_plane.configured_url()):
        return None
    handler = _CLI_HANDLERS.get(action)
    if handler is None:
        supported = ", ".join(sorted(_CLI_HANDLERS))
        return _cli_err(
            f"kanban: {action!r} is not available on the Aurora control plane (supported: {supported})"
        )
    base_url = (
        ak._env_lookup(aurora_env.AURORA_URL_ENV_KEYS)
        or control_plane.configured_url()
        or None
    )
    api_token = ak.control_plane_token() or control_plane.configured_token()
    cli = client or ak.AuroraKanbanClient(base_url=base_url, api_token=api_token)
    as_json = bool(getattr(args, "json", False))
    try:
        return int(handler(args, cli, as_json) or 0)
    except (ak.AuroraKanbanError, control_plane.ControlPlaneError, ValueError, OSError) as exc:
        return _cli_err(f"kanban: {exc}", 1)
