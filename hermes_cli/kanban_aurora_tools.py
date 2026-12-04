"""Aurora control-plane dispatch for ``tools.kanban_tools``.

When ``control_plane.url`` (or ``HERMES_CONTROL_PLANE_URL`` / ``HERMES_AURORA_CP_URL``) or
``HERMES_AURORA_KANBAN=1`` is set, agent ``kanban_*`` tool calls route directly to the Aurora
REST API over HTTP and never touch a local SQLite ``kanban.db``. Unset,
:func:`try_tool_dispatch` returns ``None`` and upstream's local SQLite handlers run untouched.
"""

from __future__ import annotations

import base64
import binascii
from datetime import UTC, datetime, timedelta
import hashlib
import json
import logging
import os
import re
from typing import Any, Callable, Mapping, Optional
import urllib.parse

from agent.delegation_context import is_dispatcher_owned_worker_context
from agent.redact import redact_sensitive_text
from hermes_cli import control_plane
from hermes_cli.control_plane import ControlPlaneClient, ControlPlaneError
from tools.kanban_tools_schemas import normalize_completion_outcome


def _ak():
    from hermes_cli import aurora_kanban

    return aurora_kanban

logger = logging.getLogger(__name__)

CHOICE_LABEL_MAX = 60
COMPLETION_MARK = "completion-sha256="
_CONTINUE_MAX_RESUME_S = 86400
_CONTINUE_UNPROBED_MAX_S = 7200
_PROBE_BACKSTOP_S = 86400
_SCHEDULED_UNTIL_RE = re.compile(r"\bSCHEDULED_UNTIL=([^\s,;]+)")
_TERMINAL_STATUSES = frozenset({"done", "archived", "cancelled"})
_LEASED_TOOLS = frozenset({
    "kanban_complete",
    "kanban_continue",
    "kanban_block",
    "kanban_schedule",
    "kanban_ask_human",
    "kanban_wait",
    "kanban_depend_on",
    "kanban_request_review",
    "kanban_request_changes",
    "kanban_heartbeat",
    "kanban_attach",
})


def aurora_tools_enabled(env: Optional[Mapping[str, str]] = None) -> bool:
    """An explicit Aurora flag must fail closed even if its URL is missing."""
    src_env = os.environ if env is None else env
    explicit = src_env.get("HERMES_AURORA_KANBAN")
    if explicit is not None and str(explicit).strip() != "":
        return str(explicit).strip().lower() in ("1", "true", "yes", "on")
    if _ak().is_enabled(env=env):
        return True
    return bool(control_plane.configured_url(env=src_env))


def _err(message: str, **extra: Any) -> str:
    return json.dumps({"ok": False, "source": "aurora", "error": message, **extra})


def _redact(value: Any) -> str:
    return redact_sensitive_text(str(value), force=True)


def _redact_opt(value: Any) -> Optional[str]:
    if value is None:
        return None
    text = str(value).strip()
    return _redact(text) if text else None


def _redact_metadata(metadata: dict[str, Any]) -> dict[str, Any]:
    from agent.redact_structured import redact_structured

    return redact_structured(metadata)


def completion_digest(md: Mapping[str, Any]) -> str:
    canon = json.dumps(md, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(canon.encode("utf-8")).hexdigest()


_completion_digest = completion_digest


def _clamp_label(raw: Any) -> str:
    text = str(raw or "").strip()
    if len(text) <= CHOICE_LABEL_MAX:
        return text
    return text[: CHOICE_LABEL_MAX - 1].rstrip() + "…"


def _clamp_choice_list(items: Any) -> list[dict[str, Any]]:
    if not isinstance(items, (list, tuple)):
        return []
    out: list[dict[str, Any]] = []
    for item in items:
        if isinstance(item, Mapping):
            label = _clamp_label(item.get("label") or item.get("value") or "")
            value = str(item.get("value") if item.get("value") is not None else label).strip()
            if label and value:
                out.append({**dict(item), "label": label, "value": value})
        elif isinstance(item, str) and item.strip():
            clamped = _clamp_label(item)
            out.append({"label": clamped, "value": item.strip()})
    return out


def _normalize_human_request_and_choices(
    raw_choices: Any,
    raw_hr: Any,
) -> tuple[list[dict[str, Any]], Optional[dict[str, Any]]]:
    hr: Optional[dict[str, Any]] = None
    if isinstance(raw_hr, Mapping):
        hr = dict(raw_hr)
        if "choices" in hr:
            hr["choices"] = _clamp_choice_list(hr.get("choices"))
    elif isinstance(raw_hr, str) and raw_hr.strip():
        try:
            parsed = json.loads(raw_hr)
            if isinstance(parsed, dict):
                hr = parsed
                if "choices" in hr:
                    hr["choices"] = _clamp_choice_list(hr.get("choices"))
        except ValueError:
            hr = None
    choices = _clamp_choice_list(raw_choices)
    if not choices and hr and isinstance(hr.get("choices"), list):
        choices = list(hr["choices"])
    return choices, hr


def _current_session_id(env: Mapping[str, str]) -> Optional[str]:
    if env is os.environ:
        from gateway.session_context import get_session_env

        return get_session_env("HERMES_SESSION_ID", "") or None
    return env.get("HERMES_SESSION_ID") or None


def _env_task_id(env: Mapping[str, str]) -> str:
    if not is_dispatcher_owned_worker_context():
        return ""
    cp_card = env.get("HERMES_CONTROL_PLANE_CARD_ID")  # health: allow HX002 -- worker control-plane card id injected by worker daemon
    return (cp_card or env.get("HERMES_KANBAN_TASK") or "").strip()


def _resolve_tid(args: Mapping[str, Any], env: Mapping[str, str]) -> tuple[str, str]:
    default_tid = _env_task_id(env)
    explicit = str(args.get("task_id") or args.get("id") or "").strip()
    return (explicit or default_tid), default_tid


def _lease_creds(tid: str, default_tid: str, env: Mapping[str, str]) -> tuple[str, str]:
    """Return ``(run_id, lease_token)`` only when this worker owns the lease on ``tid``."""
    if not is_dispatcher_owned_worker_context():
        return "", ""
    run_id = str(env.get("HERMES_CONTROL_PLANE_RUN_ID") or "").strip() if is_dispatcher_owned_worker_context() else ""
    lease_token = (
        str(env.get("HERMES_CONTROL_PLANE_LEASE_TOKEN") or "").strip() if is_dispatcher_owned_worker_context() else ""
    )
    if run_id and lease_token and default_tid and tid == default_tid:
        return run_id, lease_token
    return "", ""


def _run_fence(run_id: str, lease_token: str) -> dict[str, str]:
    if run_id and lease_token:
        from hermes_cli.aurora_structural import parse_uuid_pair

        cid_run, cid_tok = parse_uuid_pair(run_id, lease_token) or (run_id, lease_token)
        return {"expected_run_id": cid_run, "lease_token": cid_tok}
    return {}


def _coerce_list(value: Any) -> list[str]:
    if value is None:
        return []
    if isinstance(value, str):
        return [s.strip() for s in value.split(",") if s.strip()]
    if isinstance(value, (list, tuple)):
        return [str(x).strip() for x in value if str(x).strip()]
    return []


# --- Client adapter helpers (ControlPlaneClient + AuroraKanbanClient + duck-typed fakes) ---


def _get_card_envelope(cli: Any, tid: str) -> dict[str, Any]:
    if hasattr(cli, "get_card_detail"):
        out = cli.get_card_detail(tid)
        return out if isinstance(out, dict) else {"card": out}
    out = cli.get_card(tid)
    if isinstance(out, dict) and isinstance(out.get("card"), dict):
        return out
    return {"card": out if isinstance(out, dict) else {}}


def _get_card_record(cli: Any, tid: str) -> dict[str, Any]:
    env = _get_card_envelope(cli, tid)
    card = env.get("card")
    return card if isinstance(card, dict) else {}


def _create_card_envelope(cli: Any, payload: Mapping[str, Any]) -> tuple[dict[str, Any], dict[str, Any]]:
    raw = cli.create_card(payload)
    if isinstance(raw, dict) and isinstance(raw.get("card"), dict):
        return raw, raw["card"]
    card = raw if isinstance(raw, dict) else {}
    return {"created": True, "card": card}, card


def _patch_card(cli: Any, tid: str, fields: Mapping[str, Any], *, actor: str) -> dict[str, Any]:
    if hasattr(cli, "patch_card"):
        return cli.patch_card(tid, fields, actor=actor)
    body = dict(fields)
    if actor and "actor" not in body:
        body["actor"] = actor
    return cli.update_card(tid, body)


def _post_comment(cli: Any, tid: str, body: str, *, author: str) -> dict[str, Any]:
    if hasattr(cli, "comment"):
        return cli.comment(tid, body, author=author)
    return cli.add_comment(tid, body, author=author)


def _extract_metadata_completion_outcome(metadata: Optional[dict[str, Any]]) -> Optional[str]:
    if not isinstance(metadata, dict):
        return None
    raw = metadata.get("completion_outcome")
    if not isinstance(raw, str):
        return None
    try:
        return normalize_completion_outcome(raw)
    except ValueError:
        return None


def _lease_complete(
    cli: Any,
    run_id: str,
    lease_token: str,
    *,
    summary: Optional[str],
    result: Optional[str],
    next_status: str,
    metadata: Optional[dict[str, Any]],
    session_id: Optional[str],
    completion: Optional[dict[str, Any]] = None,
    exit_envelope: Optional[dict[str, Any]] = None,
    completion_outcome: Optional[str] = None,
) -> dict[str, Any]:
    resolved_outcome = completion_outcome
    if resolved_outcome is not None:
        try:
            resolved_outcome = normalize_completion_outcome(resolved_outcome)
        except ValueError:
            pass
    else:
        resolved_outcome = _extract_metadata_completion_outcome(metadata)
    return cli.lease_complete(
        run_id,
        lease_token,
        summary=summary,
        result=result,
        next_status=next_status,
        metadata=metadata,
        session_id=session_id,
        completion=completion,
        exit_envelope=exit_envelope,
        completion_outcome=resolved_outcome,
    )


def _lease_block(
    cli: Any,
    run_id: str,
    lease_token: str,
    *,
    block_kind: str,
    question: str,
    choices: list[dict[str, Any]],
    human_request: Optional[dict[str, Any]],
    session_id: Optional[str],
    clear_authority: Optional[str] = None,
) -> dict[str, Any]:
    extra = {"clear_authority": clear_authority} if clear_authority else {}
    if hasattr(cli, "lease_block"):
        return cli.lease_block(
            run_id,
            lease_token,
            block_kind=block_kind,
            question=question,
            choices=choices,
            human_request=human_request,
            session_id=session_id,
            **extra,
        )
    body: dict[str, Any] = {
        "lease_token": lease_token,
        "block_kind": block_kind,
        "question": question,
        "choices": choices,
    }
    if human_request is not None:
        body["human_request"] = human_request
    if session_id:
        body["session_id"] = session_id
    if clear_authority:
        body["clear_authority"] = clear_authority
    return cli._request("POST", f"/v1/leases/{urllib.parse.quote(run_id, safe='')}/block", body=body)


class _StampClientAdapter:
    """Adapt ``ControlPlaneClient`` to ``aurora_actionability_stamp.stamp``'s minimal interface."""

    def __init__(self, cli: Any) -> None:
        self._cli = cli

    def _request(self, method: str, path: str, *, query: Any = None, body: Any = None) -> dict[str, Any]:
        try:
            if hasattr(self._cli, "_request"):
                return self._cli._request(method, path, query=query, body=body)
            return self._cli.request(method, path, query=query, body=body)
        except ControlPlaneError as exc:
            raise _ak().AuroraKanbanError(exc.status, str(exc), detail=exc.detail) from exc

    def update_card(self, card_id: str, payload: Mapping[str, Any]) -> dict[str, Any]:
        try:
            return _patch_card(self._cli, card_id, payload, actor=str(payload.get("actor") or "user"))
        except ControlPlaneError as exc:
            raise _ak().AuroraKanbanError(exc.status, str(exc), detail=exc.detail) from exc


# --- Actionability deadline & continuation helpers (shared with aurora_kanban_dispatch CLI) ---


def _schedule_fields(
    reason: str,
    wake_check: str,
    wake_every: Any,
    until: str,
    *,
    awaiting: Any = None,
    raw_awaiting: Any = None,
    wait: Any = None,
    awaiting_why: Any = None,
    check_every: Any = None,
    clock_only: bool = False,
    env: Optional[Mapping[str, str]] = None,
    tid: str = "",
) -> dict[str, Any]:
    """PATCH/schedule fields for a park: honored wake + escalation deadline written together."""
    from hermes_cli import aurora_actionability_stamp as stamp

    now = int(datetime.now(UTC).timestamp())
    meta = _ak()._build_schedule_metadata(
        reason=reason,
        wake_check=wake_check,
        wake_every=wake_every,
        until=until,
        awaiting=awaiting,
        raw_awaiting=raw_awaiting,
        wait=wait,
        awaiting_why=awaiting_why,
        check_every=check_every,
        clock_only=clock_only,
        env=env,
        tid=tid,
    )
    meta.setdefault("awaiting", None)
    meta["clock_only"] = bool(clock_only)
    meta["scheduled_until"] = stamp.wake_backstop(str(meta.get("scheduled_until") or ""), now=now)
    meta[stamp.KEY] = stamp.policy(
        "scheduled",
        kind="scheduled",
        now=now,
        wake_at=stamp.epoch(meta["scheduled_until"]),
    )
    return {"status": "scheduled", "metadata": meta}


def _landed_wake_at(card: Mapping[str, Any]) -> Optional[int]:
    from hermes_cli import aurora_actionability_stamp as stamp

    meta = card.get("metadata")
    wake = stamp.epoch(meta.get("scheduled_until")) if isinstance(meta, Mapping) else None
    return wake or stamp.epoch(card.get("scheduled_until"))


def _stamp_landed(cli: Any, tid: str, res: Any, *, kind: str, actor: str, parents: bool = False) -> None:
    """Stamp the deadline for the status the write actually landed in (read from its reply)."""
    from hermes_cli import aurora_actionability_stamp as stamp

    card = (res or {}).get("card") if isinstance(res, Mapping) else None
    status = card.get("status") if isinstance(card, Mapping) else None
    if isinstance(status, str) and isinstance(card, Mapping):
        expected_version = card.get("version")
        if type(expected_version) is not int or expected_version < 0:
            return
        wake_at = _landed_wake_at(card) if status == "scheduled" else None
        parked_at = (
            int(datetime.now(UTC).timestamp())
            if status == "scheduled"
            else stamp.epoch(card.get("blocked_at"))
        )
        if parked_at is not None:
            stamp_cli = cli if (hasattr(cli, "_request") and hasattr(cli, "update_card")) else _StampClientAdapter(cli)
            stamp.stamp(
                stamp_cli,
                tid,
                status,
                kind=kind,
                actor=actor,
                now=parked_at,
                wake_at=wake_at,
                parents=parents,
                expected_version=expected_version,
                extra={"scheduled_until": stamp.iso(wake_at)} if wake_at else None,
            )


def _stamp_created(cli: Any, res: Any, *, actor: str) -> None:
    from hermes_cli import aurora_actionability_stamp as stamp

    card = res.get("card") if isinstance(res, Mapping) else None
    if not isinstance(card, Mapping) or card.get("status") != "scheduled" or not card.get("id"):
        return
    meta = card.get("metadata") if isinstance(card.get("metadata"), Mapping) else {}
    if stamp.read(card, meta) is not None:
        return
    _stamp_landed(cli, str(card["id"]), res, kind="created", actor=actor)


def _create_stamp(status: str, parents: list[Any], actor_kind: str = "created") -> dict[str, Any]:
    from hermes_cli import aurora_actionability_stamp as stamp

    landing = "blocked" if status == "blocked" or (parents and status in ("ready", "todo")) else status
    rec = stamp.policy(
        landing,
        kind=actor_kind,
        now=int(datetime.now(UTC).timestamp()),
        parents=bool(parents) and status != "blocked",
    )
    return {stamp.KEY: rec} if rec else {}


def _stamp_link(cli: Any, tid: str, res: Any, *, actor: str) -> None:
    from hermes_cli import aurora_actionability_stamp as stamp

    card = (res or {}).get("card") if isinstance(res, Mapping) else None
    if not isinstance(card, Mapping) or card.get("status") != "blocked" or card.get("block_kind") != "dependency":
        return
    expected_version = card.get("version")
    if type(expected_version) is not int or expected_version < 0:
        return
    now = int(datetime.now(UTC).timestamp())
    blocked_at = stamp.epoch(card.get("blocked_at"))
    if not blocked_at or blocked_at < now - stamp.BLOCK_SLACK_S:
        return
    meta = card.get("metadata") if isinstance(card.get("metadata"), Mapping) else {}
    if stamp.read(card, meta) is not None:
        return
    stamp_cli = cli if (hasattr(cli, "_request") and hasattr(cli, "update_card")) else _StampClientAdapter(cli)
    stamp.stamp(
        stamp_cli,
        tid,
        "blocked",
        kind="linked",
        actor=actor,
        now=blocked_at,
        parents=True,
        expected_version=expected_version,
    )


def _continue_refusal(tid: str, default_tid: str, run_id: str, cli: Any) -> Optional[str]:
    """Return the refusal reason when ``kanban_continue`` must change nothing, or ``None``."""
    if not tid:
        return "task_id is required"
    if default_tid and tid != default_tid:
        return f"kanban_continue only ends this worker's own run ({default_tid}), not {tid}"
    if not run_id:
        return (
            "kanban_continue ends a worker run; no HERMES_CONTROL_PLANE_RUN_ID is set, so there is no run to "
            "checkpoint. Use kanban_schedule or kanban_move instead; nothing was changed"
        )
    card = _get_card_record(cli, tid)
    current = str(card.get("current_run_id") or "").strip()
    if card.get("status") != "running" or current != run_id:
        return (
            f"run {run_id} no longer holds {tid} (status={card.get('status')!r}, "
            f"current_run_id={current or None!r}); nothing was changed"
        )
    return None


# --- Individual Aurora tool handlers --------------------------------------------------------


def _tool_show(a: dict[str, Any], *, cli: Any, tid: str, **_kw: Any) -> str:
    if not tid:
        return json.dumps({
            "current_task": None,
            "hint": (
                "No dispatcher-assigned task in this session, so there is no "
                "task to show by default. Call kanban_list to see task ids on "
                "the board, then kanban_show(task_id=<id>) for full state."
            ),
        })
    detail = _get_card_envelope(cli, tid)
    card = detail.get("card") if isinstance(detail.get("card"), dict) else detail
    return json.dumps({
        "ok": True,
        "source": "aurora",
        "task": card,
        "card": card,
        "dependencies": detail.get("dependencies", []),
        "runs": detail.get("runs", []),
        "comments": detail.get("comments", []),
        "events": detail.get("events", []),
    })


def _tool_list(a: dict[str, Any], *, cli: Any, **_kw: Any) -> str:
    raw_limit = a.get("limit")
    if isinstance(raw_limit, bool):
        return _err("limit must be an integer")
    try:
        limit = 50 if raw_limit is None else int(raw_limit)
    except (TypeError, ValueError):
        return _err("limit must be an integer")
    if limit < 1 or limit > 200:
        return _err("limit must be between 1 and 200")
    status = str(a.get("status") or "").strip() or None
    lane = str(a.get("lane") or a.get("board") or "").strip() or None
    if lane == "default":
        lane = None
    tenant = str(a.get("tenant") or "").strip() or None
    owning_session_id = str(a.get("session_id") or "").strip() or None
    include_archived = bool(a.get("include_archived"))
    include_terminal = bool(
        a.get("include_terminal") or a.get("all") or include_archived or status in _TERMINAL_STATUSES
    )
    cards = cli.list_cards(
        status=status,
        lane=lane,
        tenant=tenant,
        owning_session_id=owning_session_id,
        include_archived=include_archived,
        include_terminal=include_terminal,
        limit=min(limit + 1, 500),
    )
    assignee = str(a.get("assignee") or "").strip()
    if assignee:
        cards = [c for c in cards if c.get("assignee") == assignee]
    truncated = len(cards) > limit
    tasks = cards[:limit]
    return json.dumps({
        "ok": True,
        "source": "aurora",
        "tasks": tasks,
        "count": len(tasks),
        "limit": limit,
        "truncated": truncated,
        "next_limit": min(limit * 2, 200) if truncated and limit < 200 else None,
    })


def _tool_create(
    a: dict[str, Any],
    *,
    cli: Any,
    default_tid: str,
    actor: str,
    env: Mapping[str, str],
    **_kw: Any,
) -> str:
    title = _redact_opt(a.get("title"))
    if not title:
        return _err("title is required")
    lane = str(a.get("lane") or a.get("board") or a.get("tenant") or "default").strip() or "default"
    parents = _coerce_list(a.get("parents") if a.get("parents") is not None else a.get("depends_on"))
    skills = _coerce_list(a.get("skills"))
    caps, requirement_meta = _ak()._requirements_payload(a.get("runs_on"), a.get("requires"))
    raw_status = a.get("status") or a.get("initial_status")
    if a.get("triage"):
        status = "triage"
    elif raw_status in (None, "", "running"):
        status = "todo" if parents else "ready"
    else:
        status = str(raw_status)
    choices, hr = _normalize_human_request_and_choices(
        a.get("choices") or a.get("blocking_choices"),
        a.get("human_request"),
    )
    metadata = dict(a.get("metadata") or {}) if isinstance(a.get("metadata"), Mapping) else {}
    if metadata:
        metadata = _redact_metadata(metadata)
    if hr is not None:
        metadata["human_request"] = hr
    metadata.update(_create_stamp(status, parents))
    metadata.setdefault("aurora_native", True)
    metadata["kanban_requirements"] = requirement_meta

    owning_sid = _ak()._resolve_create_owning_session(
        a.get("session_id"),
        default_tid=default_tid,
        src_env=env,
        client=cli,
    )
    create_bk: Optional[str] = None
    create_bq: Optional[str] = None
    if status == "blocked":
        create_bk = str(a.get("block_kind") or a.get("kind") or ("needs_input" if hr else "human")).strip()
        hr_q = str(hr.get("action") or hr.get("question") or "").strip() if hr else ""
        create_bq = _redact_opt(a.get("blocking_question") or a.get("reason") or hr_q or title)

    payload: dict[str, Any] = {
        "title": title,
        "body": _redact_opt(a.get("body")) or "",
        "lane": lane,
        "status": status,
        "priority": int(a.get("priority") or 0),
        "created_by": str(a.get("created_by") or actor),
        "workspace_kind": str(a.get("workspace_kind") or a.get("workspace") or "scratch"),
    }
    optional_fields = {
        "tenant": a.get("tenant") or env.get("HERMES_TENANT"),
        "project_id": a.get("project") if "project" in a else a.get("project_id"),
        "assignee": a.get("assignee"),
        "required_capabilities": caps or None,
        "skills": skills or None,
        "model_override": a.get("model_override") or a.get("model"),
        "provider_override": a.get("provider_override") or a.get("provider"),
        "reasoning_effort": a.get("reasoning_effort"),
        "branch_name": a.get("branch_name") or a.get("branch"),
        "completion_contract": a.get("completion_contract"),
        "max_runtime_seconds": int(a["max_runtime_seconds"]) if a.get("max_runtime_seconds") is not None else None,
        "idempotency_key": a.get("idempotency_key"),
        "owning_session_id": owning_sid,
        "depends_on": parents or None,
        "block_kind": create_bk,
        "blocking_question": create_bq,
        "blocking_choices": choices or None,
        "human_request": hr,
        "metadata": metadata or None,
    }
    for k, v in optional_fields.items():
        if v not in (None, ""):
            payload[k] = v
    raw_resp, card = _create_card_envelope(cli, payload)
    _stamp_created(cli, raw_resp, actor=actor)
    card_id = card.get("id") if isinstance(card, dict) else None
    return json.dumps({
        "ok": True,
        "source": "aurora",
        "task_id": card_id,
        "status": card.get("status") if isinstance(card, dict) else status,
        "card": card,
    })


def _tool_comment(a: dict[str, Any], *, cli: Any, tid: str, actor: str, **_kw: Any) -> str:
    body = _redact_opt(a.get("body") or a.get("message"))
    if not tid:
        return _err("task_id is required: discover task ids with kanban_list, or pass an explicit task_id.")
    if not body:
        return _err("body is required")
    res = _post_comment(cli, tid, body, author=actor)
    return json.dumps({"ok": True, "source": "aurora", "task_id": tid, **(res if isinstance(res, dict) else {})})


def _tool_complete(
    a: dict[str, Any],
    *,
    cli: Any,
    tid: str,
    default_tid: str,
    actor: str,
    env: Mapping[str, str],
) -> str:
    if not tid:
        return _err("task_id is required")
    try:
        completion_outcome = normalize_completion_outcome(a.get("completion_outcome"))
    except ValueError as exc:
        return _err(str(exc))
    metadata = a.get("metadata")
    if metadata is not None and not isinstance(metadata, dict):
        return _err(f"metadata must be an object/dict, got {type(metadata).__name__}")
    summary = _redact_opt(a.get("summary"))
    result = _redact_opt(a.get("result"))
    text = summary or result
    if not text:
        return _err("provide at least one of: summary (preferred), result")
    if isinstance(metadata, dict):
        metadata = _redact_metadata(metadata)
    if completion_outcome is not None:
        metadata = dict(metadata) if isinstance(metadata, dict) else {}
        metadata["completion_outcome"] = completion_outcome
    else:
        completion_outcome = _extract_metadata_completion_outcome(metadata)
    run_id, lease_token = _lease_creds(tid, default_tid, env)
    if run_id and lease_token:
        from hermes_cli.run_exit_envelope import build_run_exit_envelope, write_run_exit_envelope

        envelope = build_run_exit_envelope("completed", summary=text, completion=metadata)
        write_run_exit_envelope("completed", summary=text, completion=metadata, env=env)
        lease_summary = text
        if metadata:
            current = _get_card_record(cli, tid)
            merged = dict(current.get("metadata") or {}) if isinstance(current.get("metadata"), dict) else {}
            merged["completion"] = {"run_id": run_id, "metadata": dict(metadata)}
            _patch_card(cli, tid, {"metadata": merged, **_run_fence(run_id, lease_token)}, actor=actor)
            lease_summary = f"{COMPLETION_MARK}{completion_digest(metadata)} {text}"
        resp = _lease_complete(
            cli,
            run_id,
            lease_token,
            summary=lease_summary[:240],
            result=text,
            next_status="done",
            metadata=metadata,
            session_id=_current_session_id(env),
            completion=metadata,
            exit_envelope=envelope,
            completion_outcome=completion_outcome,
        )
        _ak().invalidate_kanban_cache(tid)
        return json.dumps({"ok": True, "source": "aurora", "task_id": tid, "run_id": run_id, **resp})
    patch_payload: dict[str, Any] = {"status": "done", "result": text}
    if completion_outcome is not None:
        patch_payload["metadata"] = {
            "completion_outcome": completion_outcome,
            "completion_outcome_resolved": False,
        }
    res = _patch_card(cli, tid, patch_payload, actor=actor)
    out: dict[str, Any] = {"ok": True, "source": "aurora", "task_id": tid, "status": "done", **res}
    extra_metadata = (
        {k: v for k, v in metadata.items() if k != "completion_outcome"}
        if isinstance(metadata, dict)
        else {}
    )
    if extra_metadata:
        out["warning"] = "completion metadata not recorded: only the card's own leased run records it"
    return json.dumps(out)


def _has_nonempty_wait_selector(wait_dict: Mapping[str, Any]) -> bool:
    for key in ("target", "ref", "repo", "pr_number", "gh_run_id", "git_sha", "target_card_id"):
        val = wait_dict.get(key)
        if val in (None, "", False):
            continue
        if isinstance(val, str) and not val.strip():
            continue
        if isinstance(val, int) and int(val) < 1:
            continue
        return True
    return False


def _has_non_clock_continue_wait(
    raw_wait: Any,
    awaiting: Optional[Mapping[str, Any]],
    *,
    tid: str = "",
) -> bool:
    """Return True when ``wait`` or ``awaiting`` supplies a native Aurora CP non-clock wake trigger."""
    from hermes_cli.aurora_structural import (
        CARD_WAIT_KINDS,
        CLOCK_WAIT_KINDS,
        CP_WAITS_ENDPOINT_KINDS,
        _parse_wait_input,
    )

    non_clock_kinds = CP_WAITS_ENDPOINT_KINDS - CLOCK_WAIT_KINDS - {"named_probe"}
    wait_dict = _parse_wait_input(raw_wait)
    if isinstance(wait_dict, Mapping):
        kind = str(wait_dict.get("kind") or "").strip().lower()
        if kind in non_clock_kinds and _has_nonempty_wait_selector(wait_dict):
            if kind in CARD_WAIT_KINDS:
                tcid = str(wait_dict.get("target_card_id") or wait_dict.get("target") or wait_dict.get("ref") or "").strip()
                if not tcid or (tid and tcid == tid):
                    return False
            return True
    if isinstance(awaiting, Mapping):
        akind = str(awaiting.get("kind") or "").strip().lower()
        aref = str(awaiting.get("ref") or "").strip()
        if akind in non_clock_kinds and aref:
            if akind in CARD_WAIT_KINDS and tid and aref == tid:
                return False
            return True
    return False


def _parse_continue_args(
    a: Mapping[str, Any],
    *,
    tid: str = "",
) -> tuple[str, int, str, Optional[int], Any] | str:
    from hermes_cli.aurora_structural import clean_wake_check

    checkpoint = _redact_opt(a.get("checkpoint") or a.get("summary"))
    if not checkpoint:
        return "checkpoint is required — describe what is done, current state, and exact next steps"
    raw_after = a.get("resume_after_seconds", 0)
    if raw_after is None:
        after = 0
    elif isinstance(raw_after, bool) or not isinstance(raw_after, int):
        return f"resume_after_seconds must be an integer between 0 and {_CONTINUE_MAX_RESUME_S}"
    else:
        after = raw_after
        if after < 0 or after > _CONTINUE_MAX_RESUME_S:
            return f"resume_after_seconds must be between 0 and {_CONTINUE_MAX_RESUME_S}"
    if a.get("clock_only") is not None and not isinstance(a.get("clock_only"), bool):
        return "clock_only must be true or false"
    raw_every = a.get("check_every") if a.get("check_every") is not None else a.get("wake_every_seconds")
    check_every: Optional[int] = None
    if raw_every is not None:
        if isinstance(raw_every, bool) or not isinstance(raw_every, int):
            return "check_every must be an integer number of seconds"
        check_every = max(120, min(raw_every, 21600))
    awaiting = _ak()._normalize_awaiting(a.get("awaiting"), a.get("awaiting_why"))
    wake_check = str(a.get("wake_check") or "").strip()
    eff_wc = clean_wake_check(wake_check)
    if (
        after > _CONTINUE_UNPROBED_MAX_S
        and not eff_wc
        and not a.get("clock_only")
        and not _has_non_clock_continue_wait(a.get("wait"), awaiting, tid=tid)
    ):
        return (
            f"resume_after_seconds over {_CONTINUE_UNPROBED_MAX_S} requires a typed non-clock wait "
            "(prefer wait={'kind': 'merge_queue'|'github_pr_checks'|'github_run'|'git_ancestor'|'card_state', "
            "'target': ...} or call kanban_wait directly; otherwise needs wake_check or clock_only=True "
            "for a pure time wait)"
        )
    return checkpoint, after, wake_check, check_every, awaiting


def _park_continue_via_waits(
    cli: Any,
    tid: str,
    *,
    cp_wait: Mapping[str, Any],
    continuation: Mapping[str, Any],
    awaiting: Any,
    clock_only: bool,
    watch: Optional[bool],
    after: int,
    eff_wc: str,
    check_every: Optional[int],
    checkpoint: str,
    actor: str,
    run_id: str,
    lease_token: str,
    fence: Mapping[str, str],
    now: datetime,
    env: Mapping[str, str],
) -> tuple[dict[str, Any], str]:
    from hermes_cli import aurora_actionability_stamp as stamp
    from hermes_cli.aurora_structural import _build_cp_wait_request_body, _cp_request
    from hermes_cli.run_exit_envelope import write_run_exit_envelope

    now_s = int(now.timestamp())
    wake_at = (
        (now + timedelta(seconds=after)).strftime("%Y-%m-%dT%H:%M:%SZ")
        if after
        else stamp.wake_backstop("", now=now_s)
    )
    deadline_rec = stamp.policy("scheduled", kind="continued", now=now_s, wake_at=stamp.epoch(wake_at))
    norm_awaiting = dict(awaiting) if isinstance(awaiting, Mapping) and awaiting else None
    meta: dict[str, Any] = {
        "continuation": dict(continuation),
        "wait": dict(cp_wait),
        "awaiting": norm_awaiting,
        "clock_only": bool(clock_only),
        "watch": bool(watch) if watch is not None else False,
        "scheduled_until": wake_at,
        stamp.KEY: deadline_rec,
    }
    _patch_card(cli, tid, {"metadata": meta, **fence}, actor=actor)
    uuid_fence = (fence["expected_run_id"], fence["lease_token"]) if fence else None
    eff_check_every = (check_every or 900) if eff_wc else check_every
    extra_pred: dict[str, Any] = {
        "awaiting": norm_awaiting,
        "clock_only": bool(clock_only),
    }
    if deadline_rec is not None:
        extra_pred[stamp.KEY] = deadline_rec
    wait_body = _build_cp_wait_request_body(
        cp_wait,
        deadline_at=wake_at,
        check_every_seconds=eff_check_every,
        note=f"kanban_continue: {checkpoint.splitlines()[0][:200]}",
        watch=watch,
        wake_check=eff_wc,
        actor=actor,
        session_id=_current_session_id(env),
        uuid_fence=uuid_fence,
        extra_predicate=extra_pred,
    )
    res = _cp_request(cli, "POST", f"/v1/cards/{urllib.parse.quote(tid, safe='')}/waits", body=wait_body)
    _ak().invalidate_kanban_cache(tid)
    if run_id and lease_token:
        write_run_exit_envelope(
            "scheduled",
            summary=checkpoint.splitlines()[0][:200],
            retry_after_at=wake_at,
            env=env,
        )
    return res, wake_at


def _tool_continue(
    a: dict[str, Any],
    *,
    cli: Any,
    tid: str,
    default_tid: str,
    actor: str,
    env: Mapping[str, str],
) -> str:
    from hermes_cli.aurora_structural import (
        clean_wake_check,
        normalize_and_validate_wait,
        project_cp_schedule_wait,
        reject_ephemeral_wake_check,
    )

    parsed = _parse_continue_args(a, tid=tid)
    if isinstance(parsed, str):
        return _err(parsed)
    checkpoint, after, wake_check, check_every, awaiting = parsed
    if not tid:
        return _err("task_id is required")
    if default_tid and tid != default_tid:
        return _err(f"kanban_continue only ends this worker's own run ({default_tid}), not {tid}", task_id=tid)
    run_id = str(env.get("HERMES_CONTROL_PLANE_RUN_ID") or "").strip() if is_dispatcher_owned_worker_context() else ""
    lease_token = (
        str(env.get("HERMES_CONTROL_PLANE_LEASE_TOKEN") or "").strip() if is_dispatcher_owned_worker_context() else ""
    )
    if not run_id:
        return _err(
            "kanban_continue ends a worker run; no HERMES_CONTROL_PLANE_RUN_ID is set, so there is no run to "
            "checkpoint. Use kanban_schedule or kanban_move instead; nothing was changed",
            task_id=tid,
        )
    eff_wc = clean_wake_check(wake_check)
    if eff_wc:
        reject_ephemeral_wake_check(eff_wc, env=env)
    clock_only = a.get("clock_only") is True
    parked = bool(after or eff_wc or a.get("wait") is not None or a.get("awaiting") is not None)
    cp_wait: Optional[dict[str, Any]] = None
    if parked:
        normalized_wait = normalize_and_validate_wait(
            raw_wait=a.get("wait"),
            raw_awaiting=a.get("awaiting"),
            normalized_awaiting=awaiting,
            wake_check=eff_wc,
            clock_only=clock_only,
            env=env,
        )
        cp_wait = project_cp_schedule_wait(
            normalized_wait,
            eff_wc=eff_wc,
            clock_only=clock_only,
            tid=tid,
        )
    refusal = _continue_refusal(tid, default_tid, run_id, cli)
    if refusal is not None:
        return _err(refusal, task_id=tid)
    now = datetime.now(UTC)
    continuation: dict[str, Any] = {"run_id": run_id, "at": now.isoformat(), "resume_after_seconds": after}
    if isinstance(a.get("metadata"), Mapping):
        continuation["metadata"] = _redact_metadata(dict(a["metadata"]))
    if awaiting is not None:
        continuation["awaiting"] = awaiting
    if cp_wait is not None:
        continuation["wait"] = cp_wait
    _post_comment(cli, tid, f"Continue checkpoint (run {run_id}):\n\n{checkpoint}", author=actor)
    fence = _run_fence(run_id, lease_token)
    watch = a.get("watch") if isinstance(a.get("watch"), bool) else None
    wake_at: Optional[str] = None
    if parked and cp_wait is not None:
        res, wake_at = _park_continue_via_waits(
            cli,
            tid,
            cp_wait=cp_wait,
            continuation=continuation,
            awaiting=awaiting,
            clock_only=clock_only,
            watch=watch,
            after=after,
            eff_wc=eff_wc,
            check_every=check_every,
            checkpoint=checkpoint,
            actor=actor,
            run_id=run_id,
            lease_token=lease_token,
            fence=fence,
            now=now,
            env=env,
        )
    else:
        res = _patch_card(
            cli,
            tid,
            {"status": "ready", "metadata": {"continuation": continuation}, **fence},
            actor=actor,
        )
    landed = str(((res or {}).get("card") or {}).get("status") or ("scheduled" if parked else "ready"))
    when = (
        f" after {after}s"
        if after
        else " when its wake_check passes"
        if eff_wc
        else f" when {cp_wait['kind']} is satisfied"
        if (parked and cp_wait is not None)
        else " now"
    )
    return json.dumps({
        "ok": True,
        "source": "aurora",
        "task_id": tid,
        "status": landed,
        "continuation": continuation,
        "wake_at": wake_at,
        "next": f"Checkpoint saved; a fresh run will resume this card{when}. End your turn; do not call more tools.",
    })


def _tool_block(
    a: dict[str, Any],
    *,
    cli: Any,
    tid: str,
    default_tid: str,
    actor: str,
    env: Mapping[str, str],
) -> str:
    from hermes_cli.aurora_structural import HUMAN_ASK_BLOCK_KINDS, is_structural_v1_human_request
    from hermes_cli.run_exit_envelope import write_run_exit_envelope

    if not tid:
        return _err("task_id is required")
    clear_authority = str(a.get("clear_authority") or "").strip()
    choices, hr = _normalize_human_request_and_choices(a.get("choices"), a.get("human_request"))
    hr_action = str(hr.get("action") or hr.get("question") or "").strip() if hr else ""
    question = _redact_opt(a.get("reason") or a.get("question") or hr_action)
    if not question:
        return _err("reason is required — explain what input you need")
    raw_kind = str(a.get("block_kind") or a.get("kind") or "").strip()
    if not raw_kind:
        if clear_authority == "owning_session" and (hr is None or set(hr.keys()) <= {"clear_authority"}):
            raw_kind = "assignment"
        elif hr is not None:
            raw_kind = "needs_input"
        elif _SCHEDULED_UNTIL_RE.search(question):
            raw_kind = "time"
        else:
            raw_kind = "human"

    is_worker_run = is_dispatcher_owned_worker_context() and bool(
        str(env.get("HERMES_CONTROL_PLANE_RUN_ID") or "").strip() or default_tid
    )
    if (
        is_worker_run
        and raw_kind.lower() in HUMAN_ASK_BLOCK_KINDS
        and clear_authority != "owning_session"
        and not is_structural_v1_human_request(hr, choices)
    ):
        return _err(
            "Unstructured human asks via kanban_block are retired. Call kanban_ask_human with structured "
            "title, situation, tried, why_human, and choices (or use kanban_wait for CI/deploy/timer waits, "
            "kanban_depend_on for card dependencies, or clear_authority='owning_session' for Repo Manager triage).",
            code="use_kanban_ask_human",
            task_id=tid,
        )

    run_id, lease_token = _lease_creds(tid, default_tid, env)
    if run_id and lease_token:
        resp = _lease_block(
            cli,
            run_id,
            lease_token,
            block_kind=raw_kind,
            question=question,
            choices=choices,
            human_request=hr,
            session_id=_current_session_id(env),
            clear_authority=clear_authority or None,
        )
        _ak().invalidate_kanban_cache(tid)
        _stamp_landed(cli, tid, resp, kind="blocked", actor=actor)
        landed_status = str(((resp or {}).get("card") or {}).get("status") or "").strip()
        env_kind = "scheduled" if (raw_kind == "time" or landed_status == "scheduled") else "blocked"
        write_run_exit_envelope(env_kind, summary=question, env=env)
        return json.dumps({"ok": True, "source": "aurora", "task_id": tid, "block_kind": raw_kind, **resp})
    patch_fields: dict[str, Any] = {
        "status": "blocked",
        "block_kind": raw_kind,
        "blocking_question": question,
    }
    if choices:
        patch_fields["blocking_choices"] = choices
    if hr is not None:
        patch_fields["human_request"] = hr
    res = _patch_card(cli, tid, patch_fields, actor=actor)
    _stamp_landed(cli, tid, res, kind="blocked", actor=actor)
    return json.dumps({
        "ok": True,
        "source": "aurora",
        "task_id": tid,
        "status": "blocked",
        "block_kind": raw_kind,
        **res,
    })


def _sync_leased_schedule_metadata(
    cli: Any,
    tid: str,
    res: dict[str, Any],
    *,
    watch: Optional[bool],
    clock_only: bool,
    schedule_meta: Mapping[str, Any],
    actor: str,
) -> dict[str, Any]:
    from hermes_cli.aurora_structural import sync_card_metadata_after_wait

    res_card = res.get("card") if isinstance(res, Mapping) else None
    res_meta = (
        res_card.get("metadata")
        if isinstance(res_card, Mapping) and isinstance(res_card.get("metadata"), Mapping)
        else {}
    )
    meta_sync: dict[str, Any] = {}
    if watch is not None or res_meta.get("watch") is True:
        meta_sync["watch"] = schedule_meta["watch"]
    if clock_only or res_meta.get("clock_only") is True:
        meta_sync["clock_only"] = schedule_meta["clock_only"]
    if schedule_meta["awaiting"] is not None or res_meta.get("awaiting") is not None:
        meta_sync["awaiting"] = schedule_meta["awaiting"]
        meta_sync["awaiting_why"] = schedule_meta["awaiting_why"]
    if not meta_sync:
        return res
    return sync_card_metadata_after_wait(cli, tid, res, meta_sync, actor=actor)


def _tool_schedule(
    a: dict[str, Any],
    *,
    cli: Any,
    tid: str,
    default_tid: str,
    actor: str,
    env: Mapping[str, str],
) -> str:
    from hermes_cli import aurora_actionability_stamp as stamp
    from hermes_cli.aurora_structural import (
        _bad_request,
        _build_cp_wait_request_body,
        _cp_request,
        clean_wake_check,
        normalize_and_validate_wait,
        parse_iso_deadline,
        project_cp_schedule_wait,
        reject_ephemeral_wake_check,
    )

    if not tid:
        return _err("task_id is required")
    reason = _redact_opt(a.get("reason") or a.get("note"))
    until = str(a.get("deadline_at") or a.get("scheduled_until") or a.get("until") or "").strip()
    if not until and reason:
        m = _SCHEDULED_UNTIL_RE.search(reason)
        if m:
            until = m.group(1)
    raw_wc = str(a.get("wake_check") or a.get("check_cmd") or a.get("check") or "").strip()
    eff_wc = clean_wake_check(raw_wc)
    if eff_wc:
        reject_ephemeral_wake_check(eff_wc, env=env)
    raw_every = (
        a.get("wake_every_seconds")
        if a.get("wake_every_seconds") is not None
        else a.get("check_every") if a.get("check_every") is not None else a.get("wake_every")
    )
    if isinstance(raw_every, bool):
        raise _bad_request("invalid_check_every", "wake_every_seconds must be an integer")
    eff_every: Optional[int] = max(30, int(raw_every)) if raw_every is not None else None
    ak = _ak()
    raw_awaiting = a.get("awaiting")
    awaiting = ak._normalize_awaiting(raw_awaiting, a.get("awaiting_why"))
    raw_wait = a.get("wait")
    if raw_wait is None and isinstance(a.get("wake_on_card"), Mapping) and a["wake_on_card"].get("card_id"):
        raw_wait = {
            "kind": "card_state",
            "target_card_id": a["wake_on_card"]["card_id"],
            **{k: a["wake_on_card"][k] for k in ("until_statuses", "from_statuses") if k in a["wake_on_card"]},
        }
    clock_only = a.get("clock_only") is True
    normalized_wait = normalize_and_validate_wait(
        raw_wait=raw_wait,
        raw_awaiting=raw_awaiting,
        normalized_awaiting=awaiting,
        wake_check=eff_wc,
        until=until,
        clock_only=clock_only,
        env=env,
    )
    cp_wait = project_cp_schedule_wait(
        normalized_wait,
        eff_wc=eff_wc,
        clock_only=clock_only,
        tid=tid,
    )
    now_s = int(datetime.now(UTC).timestamp())
    deadline_at = parse_iso_deadline(until, field_name="scheduled_until") if until else stamp.wake_backstop("", now=now_s)
    deadline_rec = stamp.policy("scheduled", kind="scheduled", now=now_s, wake_at=stamp.epoch(deadline_at))
    redacted_awaiting = _redact_metadata(dict(awaiting)) if awaiting else None
    why = _redact_opt(a.get("awaiting_why"))
    why_clamped = why[:600] if why else None
    watch = a.get("watch") if isinstance(a.get("watch"), bool) else None
    extra_pred: dict[str, Any] = {
        "clock_only": bool(clock_only),
        "awaiting": redacted_awaiting,
    }
    if deadline_rec is not None:
        extra_pred[stamp.KEY] = deadline_rec
    if why_clamped:
        extra_pred["awaiting_why"] = why_clamped
    schedule_meta: dict[str, Any] = {
        "watch": bool(watch) if watch is not None else False,
        "clock_only": bool(clock_only),
        "awaiting": redacted_awaiting,
        "awaiting_why": why_clamped,
    }
    if deadline_rec is not None:
        schedule_meta[stamp.KEY] = deadline_rec

    run_id, lease_token = _lease_creds(tid, default_tid, env)
    leased = bool(run_id and lease_token)
    fence = _run_fence(run_id, lease_token)
    uuid_fence = (fence["expected_run_id"], fence["lease_token"]) if fence else None
    wait_body = _build_cp_wait_request_body(
        cp_wait,
        deadline_at=deadline_at,
        check_every_seconds=eff_every,
        note=reason,
        watch=watch,
        wake_check=eff_wc,
        actor=actor,
        session_id=_current_session_id(env),
        uuid_fence=uuid_fence,
        extra_predicate=extra_pred,
    )
    quoted_tid = urllib.parse.quote(tid, safe="")
    if leased:
        res = _cp_request(cli, "POST", f"/v1/cards/{quoted_tid}/waits", body=wait_body)
        ak.invalidate_kanban_cache(tid)
        res = _sync_leased_schedule_metadata(
            cli,
            tid,
            res,
            watch=watch,
            clock_only=clock_only,
            schedule_meta=schedule_meta,
            actor=actor,
        )
        from hermes_cli.run_exit_envelope import write_run_exit_envelope

        write_run_exit_envelope(
            "scheduled",
            summary=reason or "Scheduled",
            retry_after_at=deadline_at,
            env=env,
        )
    else:
        schedule_body: dict[str, Any] = {
            "actor": actor,
            "scheduled_until": deadline_at,
            "wait": wait_body,
            "metadata": schedule_meta,
        }
        if reason is not None:
            schedule_body["reason"] = reason
            schedule_body["schedule_reason"] = reason
        if eff_wc:
            schedule_body["wake_check"] = eff_wc
        if eff_every is not None:
            schedule_body["wake_every_seconds"] = eff_every
        res = _cp_request(cli, "POST", f"/v1/cards/{quoted_tid}/schedule", body=schedule_body)
        ak.invalidate_kanban_cache(tid)
    return json.dumps({"ok": True, "source": "aurora", "task_id": tid, "status": "scheduled", "reason": reason, **res})


def _tool_request_review(
    a: dict[str, Any],
    *,
    cli: Any,
    tid: str,
    default_tid: str,
    actor: str,
    env: Mapping[str, str],
) -> str:
    if not tid:
        return _err("task_id is required")
    summary = _redact_opt(a.get("summary"))
    if not summary:
        return _err("summary is required")
    _post_comment(cli, tid, f"Review requested:\n\n{summary}", author=actor)
    run_id, lease_token = _lease_creds(tid, default_tid, env)
    fields: dict[str, Any] = {"status": "review", **_run_fence(run_id, lease_token)}
    if a.get("reviewer"):
        fields["assignee"] = str(a["reviewer"]).strip()
    res = _patch_card(cli, tid, fields, actor=actor)
    return json.dumps({"ok": True, "source": "aurora", "task_id": tid, "status": "review", **res})


def _tool_request_changes(
    a: dict[str, Any],
    *,
    cli: Any,
    tid: str,
    default_tid: str,
    actor: str,
    env: Mapping[str, str],
) -> str:
    if not tid:
        return _err("task_id is required")
    reason = _redact_opt(a.get("reason"))
    if not reason:
        return _err("reason is required")
    _post_comment(cli, tid, f"Changes requested:\n\n{reason}", author=actor)
    run_id, lease_token = _lease_creds(tid, default_tid, env)
    res = _patch_card(cli, tid, {"status": "ready", **_run_fence(run_id, lease_token)}, actor=actor)
    return json.dumps({"ok": True, "source": "aurora", "task_id": tid, "status": "ready", **res})


def _tool_move(a: dict[str, Any], *, cli: Any, tid: str, actor: str, **_kw: Any) -> str:
    new_st = str(a.get("status") or a.get("to") or "").strip()
    if not tid or not new_st:
        return _err("task_id and status are required")
    res = _patch_card(cli, tid, {"status": new_st}, actor=actor)
    return json.dumps({"ok": True, "source": "aurora", "task_id": tid, **(res if isinstance(res, dict) else {})})


def _tool_unblock(a: dict[str, Any], *, cli: Any, tid: str, actor: str, **_kw: Any) -> str:
    if not tid:
        return _err("task_id is required")
    res = cli.card_action(tid, "unblock", actor=actor)
    return json.dumps({"ok": True, "source": "aurora", "task_id": tid, **(res if isinstance(res, dict) else {})})


def _tool_archive(a: dict[str, Any], *, cli: Any, tid: str, actor: str, **_kw: Any) -> str:
    if not tid:
        return _err("task_id is required")
    note = _redact_opt(a.get("reason") or a.get("note"))
    res = cli.card_action(tid, "archive", actor=actor, note=note)
    return json.dumps({"ok": True, "source": "aurora", "task_id": tid, **(res if isinstance(res, dict) else {})})


def _tool_link(a: dict[str, Any], *, cli: Any, tid: str, actor: str, **_kw: Any) -> str:
    parent_id = str(a.get("parent_id") or a.get("parent") or tid).strip()
    child_id = str(a.get("child_id") or a.get("child") or "").strip()
    if not parent_id or not child_id:
        return _err("both parent_id and child_id are required")
    # In Hermes Kanban, ``child_id`` waits on ``parent_id``.
    # In Aurora's API, POST /v1/cards/{waiting_id}/dependencies {"child_id": prerequisite_id}.
    res = cli.add_dependency(child_id, parent_id)
    _stamp_link(cli, child_id, res, actor=actor)
    return json.dumps({
        "ok": True,
        "source": "aurora",
        "parent_id": parent_id,
        "child_id": child_id,
        **(res if isinstance(res, dict) else {}),
    })


def _tool_unlink(a: dict[str, Any], *, cli: Any, tid: str, **_kw: Any) -> str:
    parent_id = str(a.get("parent_id") or a.get("parent") or tid).strip()
    child_id = str(a.get("child_id") or a.get("child") or "").strip()
    if not parent_id or not child_id:
        return _err("both parent_id and child_id are required")
    res = cli.remove_dependency(child_id, parent_id)
    return json.dumps({
        "ok": True,
        "source": "aurora",
        "parent_id": parent_id,
        "child_id": child_id,
        "removed": True,
        **(res if isinstance(res, dict) else {}),
    })


def _tool_heartbeat(
    a: dict[str, Any],
    *,
    cli: Any,
    tid: str,
    default_tid: str,
    env: Mapping[str, str],
    **_kw: Any,
) -> str:
    if not tid:
        return _err("task_id is required")
    from tools.kanban_tools_schemas import HEARTBEAT_PHASES

    phase = a.get("phase")
    detail = a.get("phase_detail")
    if "phase" in a and (not isinstance(phase, str) or phase not in HEARTBEAT_PHASES):
        return _err(f"phase must be one of {', '.join(HEARTBEAT_PHASES)}")
    if "phase_detail" in a and (not isinstance(detail, str) or len(detail) > 120):
        return _err("phase_detail must be a string of at most 120 characters")
    phase_fields = {"phase": phase} if phase is not None else {}
    if phase is not None and detail is not None:
        phase_fields["phase_detail"] = detail
    run_id, lease_token = _lease_creds(tid, default_tid, env)
    if run_id and lease_token:
        resp = cli.lease_heartbeat(
            run_id,
            lease_token,
            lease_ttl_seconds=90,
            session_id=_current_session_id(env),
            **phase_fields,
        )
        return json.dumps({"ok": True, "source": "aurora", "task_id": tid, **resp})
    return json.dumps({"ok": True, "source": "aurora", "task_id": tid, "noop": True})


def _tool_attachments(a: dict[str, Any], *, cli: Any, tid: str, **_kw: Any) -> str:
    if not tid:
        return _err("task_id is required")
    return json.dumps({"ok": True, "source": "aurora", "task_id": tid, "attachments": cli.list_attachments(tid)})


def _tool_attach(
    a: dict[str, Any],
    *,
    cli: Any,
    tid: str,
    default_tid: str,
    actor: str,
    env: Mapping[str, str],
) -> str:
    if not tid:
        return _err("task_id is required")
    filename = str(a.get("filename") or "").strip()
    content_b64 = str(a.get("content_base64") or "").strip()
    if not filename or not content_b64:
        return _err("filename and content_base64 are required")
    try:
        raw = base64.b64decode(content_b64, validate=True)
    except (binascii.Error, ValueError) as exc:
        return _err(f"content_base64 is not valid base64: {exc}")
    run_id, lease_token = _lease_creds(tid, default_tid, env)
    payload: dict[str, Any] = {
        "filename": os.path.basename(filename) or "attachment",
        "content_type": str(a.get("content_type") or "application/octet-stream"),
        "data_base64": base64.b64encode(raw).decode("ascii"),
        "sha256": hashlib.sha256(raw).hexdigest(),
        "uploaded_by": actor,
    }
    if run_id and lease_token:
        payload["run_id"] = run_id
        payload["lease_token"] = lease_token
    res = cli.upload_attachment(tid, payload)
    return json.dumps({"ok": True, "source": "aurora", "task_id": tid, "size": len(raw), **res})


def _tool_attach_url(a: dict[str, Any], *, tid: str, **_kw: Any) -> str:
    return _err(
        "kanban_attach_url is not supported directly on Aurora; fetch the bytes and call kanban_attach instead",
        task_id=tid or None,
    )


from hermes_cli.aurora_structural import tool_ask_human, tool_depend_on, tool_wait

_HANDLERS: dict[str, Callable[..., str]] = {
    "kanban_show": _tool_show,
    "kanban_list": _tool_list,
    "kanban_create": _tool_create,
    "kanban_comment": _tool_comment,
    "kanban_complete": _tool_complete,
    "kanban_continue": _tool_continue,
    "kanban_block": _tool_block,
    "kanban_ask_human": tool_ask_human,
    "kanban_schedule": _tool_schedule,
    "kanban_wait": tool_wait,
    "kanban_depend_on": tool_depend_on,
    "kanban_request_review": _tool_request_review,
    "kanban_request_changes": _tool_request_changes,
    "kanban_move": _tool_move,
    "kanban_unblock": _tool_unblock,
    "kanban_archive": _tool_archive,
    "kanban_link": _tool_link,
    "kanban_unlink": _tool_unlink,
    "kanban_heartbeat": _tool_heartbeat,
    "kanban_attachments": _tool_attachments,
    "kanban_attach": _tool_attach,
    "kanban_attach_url": _tool_attach_url,
}


def _dispatch_selfwork_create(
    a: dict[str, Any],
    selfwork_intent: Mapping[str, Any],
    *,
    cli: Any,
    tid: str,
    default_tid: str,
    actor: str,
    src_env: Mapping[str, str],
) -> str:
    req_id = str(selfwork_intent.get("request_id") or "").strip()
    if req_id and not a.get("idempotency_key"):
        a["idempotency_key"] = req_id
    sender = str(selfwork_intent.get("sender") or "").strip()
    if sender and not a.get("created_by"):
        a["created_by"] = sender
    raw_out = _tool_create(a, cli=cli, tid=tid, default_tid=default_tid, actor=actor, env=src_env)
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


def try_tool_dispatch(
    tool_name: str,
    args: Mapping[str, Any],
    *,
    actor: str = "worker",
    env: Optional[Mapping[str, str]] = None,
    client: Optional[Any] = None,
    **extra_kw: Any,
) -> Optional[str]:
    """Dispatch a ``kanban_*`` tool to Aurora when configured; return ``None`` for local SQLite."""
    src_env = os.environ if env is None else env
    if not aurora_tools_enabled(env=env):
        return None
    handler = _HANDLERS.get(tool_name)
    if handler is None:
        return _err(f"{tool_name} is not available on the Aurora control plane")
    a = dict(args or {})
    tid, default_tid = _resolve_tid(a, src_env)

    # Never promote a partially bound worker to the unfenced operator write path.
    if tool_name in _LEASED_TOOLS and default_tid:
        if tid != default_tid:
            if tool_name == "kanban_continue":
                return _err(
                    f"worker is scoped to task {default_tid}; kanban_continue only ends this worker's own run ({default_tid}), refusing {tool_name} on {tid}",
                    task_id=tid,
                )
            return _err(f"worker is scoped to task {default_tid}; refusing {tool_name} on {tid}")
        run_id, lease_token = _lease_creds(tid, default_tid, src_env)
        if not run_id or not lease_token:
            return _err(
                f"{tool_name} requires HERMES_CONTROL_PLANE_RUN_ID and "
                "HERMES_CONTROL_PLANE_LEASE_TOKEN for the assigned Aurora worker task",
                task_id=tid,
            )
    if tool_name == "kanban_continue" and not default_tid:
        return _err(
            "kanban_continue requires a dispatcher-assigned Aurora worker task "
            "(no HERMES_CONTROL_PLANE_RUN_ID is set)"
        )

    if tool_name == "kanban_create" and extra_kw.get("origin_intent") is not None:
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

    try:
        url = control_plane.configured_url(env=src_env) or _ak()._env_lookup(
            ("HERMES_CONTROL_PLANE_URL", "HERMES_AURORA_CP_URL"), env
        )
        token = control_plane.configured_token(env=src_env) or _ak().control_plane_token(env)
        cli = client or ControlPlaneClient(url, token=token)
        if tool_name == "kanban_create" and isinstance(extra_kw.get("selfwork_intent"), Mapping):
            return _dispatch_selfwork_create(
                a,
                extra_kw["selfwork_intent"],
                cli=cli,
                tid=tid,
                default_tid=default_tid,
                actor=actor,
                src_env=src_env,
            )
        return handler(a, cli=cli, tid=tid, default_tid=default_tid, actor=actor, env=src_env)
    except (ControlPlaneError, _ak().AuroraKanbanError) as exc:
        extra: dict[str, Any] = {"status": exc.status, "detail": exc.detail}
        if isinstance(exc.detail, Mapping) and exc.detail.get("code"):
            extra["code"] = exc.detail["code"]
        return _err(str(exc), **extra)
    except ValueError as exc:
        return _err(f"{tool_name}: {exc}")
