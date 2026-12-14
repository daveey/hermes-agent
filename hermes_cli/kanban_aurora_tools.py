"""Aurora control-plane dispatch for ``tools.kanban_tools``.

When ``control_plane.url`` (or ``HERMES_CONTROL_PLANE_URL`` / ``HERMES_AURORA_CP_URL``) or
``HERMES_AURORA_KANBAN=1`` is set, agent ``kanban_*`` tool calls route directly to the Aurora
REST API over HTTP and never touch a local SQLite ``kanban.db``. Unset,
:func:`try_tool_dispatch` returns ``None`` and upstream's local SQLite handlers run untouched.
"""

from __future__ import annotations

import base64
import binascii
from datetime import UTC, datetime
import hashlib
import json
import logging
import os
import threading
import time
from typing import Any, Callable, Mapping, Optional

from agent.delegation_context import is_dispatcher_owned_worker_context
from hermes_cli import control_plane
from hermes_cli.aurora_kanban_common import (
    COMPLETION_MARK,
    TERMINAL_STATUSES as _TERMINAL_STATUSES,
    completion_digest,
    create_stamp as _create_stamp,
    current_session_id as _current_session_id,
    env_task_id as _env_task_id,
    lease_creds as _lease_creds,
    normalize_human_request_and_choices as _normalize_human_request_and_choices,
    redact_dict as _redact_metadata,
    redact_opt as _redact_opt,
    run_fence as _run_fence,
    stamp_created as _stamp_created,
    stamp_landed as _stamp_landed,
    stamp_link as _stamp_link,
)
from hermes_cli.control_plane import ControlPlaneClient, ControlPlaneError
from hermes_cli.aurora_kanban_artifacts import preserve_artifacts
from tools.kanban_tools_schemas import normalize_completion_outcome


def _ak():
    from hermes_cli import aurora_kanban

    return aurora_kanban

logger = logging.getLogger(__name__)

_DAG_MUTATION_TOOLS = frozenset({
    "kanban_create",
    "kanban_depend_on",
    "kanban_link",
    "kanban_unlink",
})
_NON_DAG_MUTATING_WORKER_ROLES = frozenset({"", "worker", "builder"})
_WORKER_CARD_ROLE_CACHE: dict[tuple[str, str], str] = {}
_WORKER_CARD_ROLE_CACHE_MAX = 64
_ROLE_LOOKUP_STATE = threading.local()
_OWN_COMMENT_IDS: dict[tuple[str, str], set[int]] = {}
_COMMENT_POLL_LOCK = threading.Lock()
WORKER_CANNOT_MUTATE_DAG_ERROR = (
    "worker_cannot_mutate_dag: builder workers own their assigned card end-to-end and cannot "
    "create review/prerequisite cards or add dependency edges. Deliver in-card, or call "
    "kanban_block with exact file:line evidence if blocked by an out-of-scope cross-repo prerequisite."
)

_LEASED_TOOLS = frozenset({
    "kanban_complete",
    "kanban_continue",
    "kanban_block",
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


def resolve_worker_card_role(
    env: Optional[Mapping[str, str]] = None,
    *,
    base_url: Optional[str] = None,
    token: Optional[str] = None,
) -> str:
    """Resolve the active leased worker card's role, falling back to cached CP card metadata when unset.

    Pre-restart worker daemons export ``HERMES_CONTROL_PLANE_CARD_ID`` / ``RUN_ID`` / ``LEASE_TOKEN``
    without ``HERMES_WORKER_CARD_ROLE``. Consulting ``GET /v1/cards/{tid}`` once per ``(base_url, tid)``
    preserves ``kanban_create`` / ``kanban_depend_on`` visibility and ``X-Hermes-Worker-Role`` headers
    for legitimate meta-role cards (``promoter``, ``retro``, ``accelerate``, ``repo-manager``) during
    rolling worker upgrades.
    """
    src_env = os.environ if env is None else env
    raw_role = src_env.get("HERMES_WORKER_CARD_ROLE")  # health: allow HX002 -- Aurora worker daemon runtime card-role binding
    if raw_role is not None:
        return (str(raw_role).strip() or "worker").lower()
    tid = _env_task_id(src_env)
    run_id, lease_token = _lease_creds(tid, tid, src_env)
    if not (tid and run_id and lease_token and aurora_tools_enabled(env=env)):
        return "worker"
    read_file = env is None
    eff_url = str(base_url or control_plane.configured_url(env=env, read_file=read_file) or "").rstrip("/")
    if not eff_url:
        return "worker"
    cache_key = (eff_url, tid)
    cached = _WORKER_CARD_ROLE_CACHE.get(cache_key)
    if cached is not None:
        return cached
    active_keys: set[tuple[str, str]] = getattr(_ROLE_LOOKUP_STATE, "active_keys", None) or set()
    if cache_key in active_keys:
        return "worker"
    active_keys.add(cache_key)
    _ROLE_LOOKUP_STATE.active_keys = active_keys
    try:
        eff_token = token if token is not None else control_plane.configured_token(env=env, read_file=read_file)
        card = ControlPlaneClient(eff_url, token=eff_token, env=env, timeout=2.0).get_card(tid)
    except (ControlPlaneError, OSError, ValueError):
        return "worker"
    finally:
        active_keys.discard(cache_key)
    resolved = "worker"
    meta = card.get("metadata") if isinstance(card, Mapping) else None
    if isinstance(meta, Mapping):
        db_role = str(meta.get("role") or "").strip().lower()
        if db_role:
            resolved = db_role
        elif meta.get("non_blocking") is True:
            resolved = "non_blocking"
    if len(_WORKER_CARD_ROLE_CACHE) >= _WORKER_CARD_ROLE_CACHE_MAX and cache_key not in _WORKER_CARD_ROLE_CACHE:
        _WORKER_CARD_ROLE_CACHE.pop(next(iter(_WORKER_CARD_ROLE_CACHE)), None)
    _WORKER_CARD_ROLE_CACHE[cache_key] = resolved
    return resolved


def is_restricted_builder_worker_env(env: Optional[Mapping[str, str]] = None) -> bool:
    """True when an Aurora dispatcher-owned builder/worker card run must not mutate the DAG."""
    if not aurora_tools_enabled(env=env):
        return False
    src_env = os.environ if env is None else env
    if not _env_task_id(src_env) or not is_dispatcher_owned_worker_context():
        return False
    return resolve_worker_card_role(env=env) in _NON_DAG_MUTATING_WORKER_ROLES


def _err(message: str, **extra: Any) -> str:
    return json.dumps({"ok": False, "source": "aurora", "error": message, **extra})


def _resolve_tid(args: Mapping[str, Any], env: Mapping[str, str]) -> tuple[str, str]:
    from hermes_cli.aurora_kanban_common import env_task_id

    default_tid = env_task_id(env)
    explicit = str(args.get("task_id") or args.get("id") or "").strip()
    return (explicit or default_tid), default_tid


def _coerce_list(value: Any) -> list[str]:
    if value is None:
        return []
    if isinstance(value, str):
        return [s.strip() for s in value.split(",") if s.strip()]
    if isinstance(value, (list, tuple)):
        return [str(x).strip() for x in value if str(x).strip()]
    return []


def _continue_refusal(tid: str, default_tid: str, run_id: str, cli: Any) -> Optional[str]:
    """Return the refusal reason when ``kanban_continue`` must change nothing, or ``None``."""
    if not tid:
        return "task_id is required"
    if default_tid and tid != default_tid:
        return f"kanban_continue only ends this worker's own run ({default_tid}), not {tid}"
    if not run_id:
        return (
            "kanban_continue ends a worker run; no HERMES_CONTROL_PLANE_RUN_ID is set, so there is no run to "
            "checkpoint. Use kanban_wait or kanban_move instead; nothing was changed"
        )
    detail = cli.get_card_detail(tid)
    card = detail.get("card") if isinstance(detail.get("card"), dict) else detail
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
    detail = cli.get_card_detail(tid)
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
    lane = _ak().resolve_create_lane(
        lane=a.get("lane"),
        board=a.get("board"),
        project=a.get("project") if "project" in a else a.get("project_id"),
        tenant=a.get("tenant"),
    )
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
    card_kind = a.get("card_kind")
    if card_kind:
        legacy_fields = ("assignee", "runs_on", "requires", "skills", "model", "provider",
                         "model_override", "provider_override", "reasoning_effort", "branch",
                         "branch_name", "project", "project_id", "tenant", "metadata", "session_id",
                         "completion_contract", "max_runtime_seconds", "workspace_path", "goal_mode", "goal_max_turns")
        if (status not in ("ready", "todo") or hr or a.get("workspace_kind", "scratch") != "scratch"
                or any(a.get(k) for k in legacy_fields)):
            raise ValueError("typed intake does not accept legacy execution/status/approval overrides")
        raw_resp = cli.schedule_card(
            lane=lane, card_kind=card_kind, title=title, body=payload["body"],
            repo=a.get("repo"), touch_paths=_coerce_list(a.get("touch_paths")),
            priority=payload["priority"], depends_on=parents, created_by=payload["created_by"],
            idempotency_key=a.get("idempotency_key"),
            confirm_distinct_from=_coerce_list(a.get("confirm_distinct_from")),
            coalesce_comment=_redact_opt(a.get("coalesce_comment")),
        )
    else:
        if any(a.get(k) for k in ("repo", "touch_paths", "confirm_distinct_from", "coalesce_comment")):
            raise ValueError("intake fields require card_kind")
        raw_resp = cli.create_card_envelope(payload)
    card = raw_resp.get("card") if isinstance(raw_resp.get("card"), dict) else {}
    _stamp_created(cli, raw_resp, actor=actor)
    card_id = card.get("id") if isinstance(card, dict) else None
    return json.dumps({
        "ok": True,
        "source": "aurora",
        "task_id": card_id,
        "created": raw_resp.get("created", True),
        "status": card.get("status") if isinstance(card, dict) else status,
        "card": card,
    })


def _tool_comment(a: dict[str, Any], *, cli: Any, tid: str, actor: str, **_kw: Any) -> str:
    body = _redact_opt(a.get("body") or a.get("message"))
    if not tid:
        return _err("task_id is required: discover task ids with kanban_list, or pass an explicit task_id.")
    if not body:
        return _err("body is required")
    relay = a.get("relays_user_message", False)
    if type(relay) is not bool:
        return _err("relays_user_message must be a boolean")
    comment_kw = {}
    if relay:
        from hermes_cli.kanban_relayed_human import verify
        verify(_kw.get("session_id"), body=body, worker_task=_env_task_id(_kw.get("env", os.environ)))
        comment_kw["author_kind"] = "human"
    with _COMMENT_POLL_LOCK:
        res = cli.comment(tid, body, author=actor, **comment_kw)
        env = _kw.get("env", os.environ)
        run_id, _ = _lease_creds(tid, _env_task_id(env), env)
        if run_id:
            # Do not let polling observe our committed comment before its POST
            # response records the ID. Same-profile operator notes still qualify.
            if len(_OWN_COMMENT_IDS) >= 64 and (tid, run_id) not in _OWN_COMMENT_IDS:
                _OWN_COMMENT_IDS.pop(next(iter(_OWN_COMMENT_IDS)))
            _OWN_COMMENT_IDS.setdefault((tid, run_id), set()).add(res["comment"]["id"])
    return json.dumps({"ok": True, "source": "aurora", "task_id": tid, **(res if isinstance(res, dict) else {})})


def inject_worker_comments(agent: Any) -> bool:
    """Poll ordinary Aurora comments into the existing append-only steer channel.

    State belongs to the receiving agent and exact CP/card/run, not a delegate or
    another run. Failed reads/delivery retain the cursor; attempts stay throttled.
    Explicit directives already have a daemon delivery/ACK path, so omit mirrors.
    """
    # Activity heartbeats and tool completion can race in different threads.
    # Never block progress behind an in-flight poll or queue the same note twice.
    if not _COMMENT_POLL_LOCK.acquire(blocking=False):
        return False
    try:
        return _poll_worker_comments(agent)
    finally:
        _COMMENT_POLL_LOCK.release()


def schedule_worker_comments(agent: Any) -> None:
    """Keep CP I/O off activity/stream callbacks; steer() is a thread-safe queue."""
    from agent.memory_provider import spawn_context_thread

    if not _env_task_id(os.environ) or not callable(getattr(agent, "steer", None)):
        return
    if not _COMMENT_POLL_LOCK.acquire(blocking=False):
        return
    now = time.monotonic()
    if now < getattr(agent, "_aurora_comment_next_poll", 0.0):
        _COMMENT_POLL_LOCK.release()
        return
    agent._aurora_comment_next_poll = now + 6.0

    def poll():
        try:
            _poll_worker_comments(agent)
        finally:
            _COMMENT_POLL_LOCK.release()

    try:
        agent._aurora_comment_thread = spawn_context_thread(target=poll, daemon=True, name="aurora-comment-steer")
        agent._aurora_comment_thread.start()
    except RuntimeError:
        _COMMENT_POLL_LOCK.release()
        logger.debug("Aurora comment poll thread unavailable", exc_info=True)


def _poll_worker_comments(agent: Any) -> bool:
    tid = _env_task_id(os.environ)
    run_id, lease = _lease_creds(tid, tid, os.environ)
    if not (tid and run_id and lease and callable(getattr(agent, "steer", None))):
        return False
    url = control_plane.configured_url()
    key = (url, tid, run_id)
    now = time.monotonic()
    old_key, attempted, seen = getattr(agent, "_aurora_comment_poll", (None, 0.0, 0))
    if old_key != key:
        attempted, seen = 0.0, 0
    if old_key == key and now - attempted < 6.0:
        return False
    agent._aurora_comment_poll = (key, now, seen)
    try:
        cli = ControlPlaneClient(url, token=control_plane.configured_token(), timeout=2.0)
        detail = cli.get_card_detail(tid)
        card = detail["card"]
        if card["id"] != tid or card["current_run_id"] != run_id or card["status"] != "running":
            return False
        run = next((r for r in detail["runs"] if r["id"] == run_id), None)
        if run is None:
            return False
        rows = [c for c in detail["comments"] if c["id"] > seen]
        fresh = _operator_comments(rows, run, _OWN_COMMENT_IDS.get((tid, run_id), set()))
        if fresh:
            note = ("New notes on your kanban task (delivered mid-run). "
                    "Take them into account for the work you're doing right now:\n"
                    + "\n".join(f"- {c['author']}: {c['body'].strip()}" for c in fresh))
            if not agent.steer(note):
                return False
        agent._aurora_comment_poll = (key, now, max((c["id"] for c in rows), default=seen))
        return bool(fresh)
    except (ControlPlaneError, OSError, ValueError, TypeError, KeyError, RuntimeError):
        logger.debug("Aurora comment steer unavailable", exc_info=True)
        return False


def _operator_comments(rows: list[dict], run: dict, own_ids: set[int]) -> list[dict]:
    started = datetime.fromisoformat(run["started_at"])
    own_worker = f"worker:{run['worker_id']}"
    return [c for c in rows
            if c["id"] not in own_ids and c["author"] != own_worker
            and c.get("author_kind") != "system"
            and c["body"].strip() and not c["body"].startswith("[directive #")
            and datetime.fromisoformat(c["created_at"]) > started]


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
        completion_outcome = (
            normalize_completion_outcome(metadata["completion_outcome"])
            if isinstance(metadata, dict) and isinstance(metadata.get("completion_outcome"), str)
            else None
        )
    attachments = preserve_artifacts(
        a.get("artifacts"), cli=cli, tid=tid, default_tid=default_tid, actor=actor, env=env,
    )
    artifact_fields = {"attachments": attachments} if attachments else {}
    run_id, lease_token = _lease_creds(tid, default_tid, env)
    if run_id and lease_token:
        from hermes_cli.run_exit_envelope import build_run_exit_envelope, write_run_exit_envelope

        envelope = build_run_exit_envelope("completed", summary=text, completion=metadata)
        write_run_exit_envelope("completed", summary=text, completion=metadata, env=env)
        lease_summary = text
        if metadata:
            detail = cli.get_card_detail(tid)
            current = detail.get("card") if isinstance(detail.get("card"), dict) else detail
            merged = dict(current.get("metadata") or {}) if isinstance(current.get("metadata"), dict) else {}
            merged["completion"] = {"run_id": run_id, "metadata": dict(metadata)}
            cli.patch_card(tid, {"metadata": merged, **_run_fence(run_id, lease_token)}, actor=actor)
            lease_summary = f"{COMPLETION_MARK}{completion_digest(metadata)} {text}"
        resp = cli.lease_complete(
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
        return json.dumps({"ok": True, "source": "aurora", "task_id": tid, "run_id": run_id, **resp, **artifact_fields})
    patch_payload: dict[str, Any] = {"status": "done", "result": text}
    if completion_outcome is not None:
        patch_payload["metadata"] = {
            "completion_outcome": completion_outcome,
            "completion_outcome_resolved": False,
        }
    res = cli.patch_card(tid, patch_payload, actor=actor)
    out: dict[str, Any] = {"ok": True, "source": "aurora", "task_id": tid, "status": "done", **res}
    extra_metadata = (
        {k: v for k, v in metadata.items() if k != "completion_outcome"}
        if isinstance(metadata, dict)
        else {}
    )
    if extra_metadata:
        out["warning"] = "completion metadata not recorded: only the card's own leased run records it"
    out.update(artifact_fields)
    return json.dumps(out)


_RETIRED_CONTINUE_WAIT_KEYS = (
    "resume_after_seconds",
    "wake_check",
    "check_every",
    "wake_every_seconds",
    "clock_only",
    "awaiting",
    "awaiting_why",
    "wait",
    "watch",
)


def _tool_continue(
    a: dict[str, Any],
    *,
    cli: Any,
    tid: str,
    default_tid: str,
    actor: str,
    env: Mapping[str, str],
) -> str:
    checkpoint = _redact_opt(a.get("checkpoint"))
    if not checkpoint:
        return _err("checkpoint is required — describe what is done, current state, and exact next steps")
    for wait_key in _RETIRED_CONTINUE_WAIT_KEYS:
        if wait_key in a and a[wait_key] is not None:
            return _err(
                "kanban_continue only supports immediate checkpoint-and-requeue; "
                "use kanban_wait for any timed or external wait.",
                task_id=tid or None,
            )
    run_id, lease_token = _lease_creds(tid, default_tid, env)
    from hermes_cli.worker_child_settlement import bridge_advertised

    if bridge_advertised(env):
        raise RuntimeError("immediate child continuation settlement unsupported; use kanban_wait")
    refusal = _continue_refusal(tid, default_tid, run_id, cli)
    if refusal is not None:
        return _err(refusal, task_id=tid)
    now = datetime.now(UTC)
    continuation: dict[str, Any] = {"run_id": run_id, "at": now.isoformat()}
    if isinstance(a.get("metadata"), Mapping):
        continuation["metadata"] = _redact_metadata(dict(a["metadata"]))
    cli.comment(tid, f"Continue checkpoint (run {run_id}):\n\n{checkpoint}", author=actor)
    fence = _run_fence(run_id, lease_token)
    res = cli.patch_card(
        tid,
        {"status": "ready", "metadata": {"continuation": continuation}, **fence},
        actor=actor,
    )
    landed = str(((res or {}).get("card") or {}).get("status") or "ready")
    return json.dumps({
        "ok": True,
        "source": "aurora",
        "task_id": tid,
        "status": landed,
        "continuation": continuation,
        "wake_at": None,
        "next": "Checkpoint saved; a fresh run will resume this card now. End your turn; do not call more tools.",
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
    from agent.delegation_context import is_dispatcher_owned_worker_context
    from hermes_cli.aurora_structural import HUMAN_ASK_BLOCK_KINDS
    from hermes_cli.run_exit_envelope import write_run_exit_envelope

    if not tid:
        return _err("task_id is required")
    clear_authority = str(a.get("clear_authority") or "").strip()
    question = _redact_opt(a.get("reason"))
    if not question:
        return _err("reason is required — explain the operational blocker")
    raw_kind = str(a.get("kind") or "").strip()
    if not raw_kind:
        raw_kind = "assignment" if clear_authority == "owning_session" else "human"

    is_worker_run = is_dispatcher_owned_worker_context() and bool(
        str(env.get("HERMES_CONTROL_PLANE_RUN_ID") or "").strip() or default_tid
    )
    if (
        is_worker_run
        and raw_kind.lower() in HUMAN_ASK_BLOCK_KINDS
        and clear_authority != "owning_session"
    ):
        dep_hint = (
            ""
            if is_restricted_builder_worker_env(env)
            else "kanban_depend_on for card dependencies, "
        )
        return _err(
            "Unstructured human asks via kanban_block are retired. Call kanban_ask_human with structured "
            f"title, situation, tried, why_human, and choices (or use kanban_wait for CI/deploy/timer waits, "
            f"{dep_hint}or clear_authority='owning_session' for Repo Manager triage).",
            code="use_kanban_ask_human",
            task_id=tid,
        )

    run_id, lease_token = _lease_creds(tid, default_tid, env)
    if run_id and lease_token:
        resp = cli.lease_block(
            run_id,
            lease_token,
            block_kind=raw_kind,
            question=question,
            choices=[],
            human_request=None,
            session_id=_current_session_id(env),
            clear_authority=clear_authority or None,
        )
        _ak().invalidate_kanban_cache(tid)
        _stamp_landed(cli, tid, resp, kind="blocked", actor=actor)
        landed_status = str(((resp or {}).get("card") or {}).get("status") or "").strip()
        env_kind = "scheduled" if landed_status == "scheduled" else "blocked"
        write_run_exit_envelope(env_kind, summary=question, env=env)
        return json.dumps({"ok": True, "source": "aurora", "task_id": tid, "block_kind": raw_kind, **resp})
    patch_fields: dict[str, Any] = {
        "status": "blocked",
        "block_kind": raw_kind,
        "blocking_question": question,
    }
    res = cli.patch_card(tid, patch_fields, actor=actor)
    _stamp_landed(cli, tid, res, kind="blocked", actor=actor)
    return json.dumps({
        "ok": True,
        "source": "aurora",
        "task_id": tid,
        "status": "blocked",
        "block_kind": raw_kind,
        **res,
    })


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
    attachments = preserve_artifacts(
        a.get("artifacts"), cli=cli, tid=tid, default_tid=default_tid, actor=actor, env=env,
    )
    cli.comment(tid, f"Review requested:\n\n{summary}", author=actor)
    run_id, lease_token = _lease_creds(tid, default_tid, env)
    fields: dict[str, Any] = {"status": "review", **_run_fence(run_id, lease_token)}
    if a.get("reviewer"):
        fields["assignee"] = str(a["reviewer"]).strip()
    res = cli.patch_card(tid, fields, actor=actor)
    artifact_fields = {"attachments": attachments} if attachments else {}
    return json.dumps({"ok": True, "source": "aurora", "task_id": tid, "status": "review", **res, **artifact_fields})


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
    cli.comment(tid, f"Changes requested:\n\n{reason}", author=actor)
    run_id, lease_token = _lease_creds(tid, default_tid, env)
    res = cli.patch_card(tid, {"status": "ready", **_run_fence(run_id, lease_token)}, actor=actor)
    return json.dumps({"ok": True, "source": "aurora", "task_id": tid, "status": "ready", **res})


def _tool_move(a: dict[str, Any], *, cli: Any, tid: str, actor: str, **_kw: Any) -> str:
    new_st = str(a.get("status") or a.get("to") or "").strip()
    if not tid or not new_st:
        return _err("task_id and status are required")
    res = cli.patch_card(tid, {"status": new_st}, actor=actor)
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
    evidence = {k: a[k] for k in ("justification", "touch_paths", "expected_versions") if k in a}
    res = cli.remove_dependency(child_id, parent_id, **evidence)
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

    if tool_name in _DAG_MUTATION_TOOLS and is_restricted_builder_worker_env(env):
        return _err(
            WORKER_CANNOT_MUTATE_DAG_ERROR,
            code="worker_cannot_mutate_dag",
        )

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
        url = control_plane.configured_url(env=env, read_file=(env is None))
        token = control_plane.configured_token(env=env, read_file=(env is None))
        cli = client or ControlPlaneClient(url, token=token, env=env)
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
        comment_context = {"session_id": extra_kw.get("session_id")} if tool_name == "kanban_comment" else {}
        return handler(a, cli=cli, tid=tid, default_tid=default_tid, actor=actor, env=src_env, **comment_context)
    except ControlPlaneError as exc:
        extra: dict[str, Any] = {"status": exc.status, "detail": exc.detail}
        detail = exc.detail.get("detail", exc.detail) if isinstance(exc.detail, Mapping) else exc.detail
        if isinstance(detail, Mapping) and detail.get("code"):
            extra["code"] = detail["code"]
        return _err(str(exc), **extra)
    except ValueError as exc:
        return _err(f"{tool_name}: {exc}")