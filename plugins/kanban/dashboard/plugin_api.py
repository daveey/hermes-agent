"""Aurora-only Kanban dashboard routes. No local board engine or fallback."""

from __future__ import annotations

import asyncio

import importlib

import json

import logging

import os

import re

import time

from concurrent.futures import ThreadPoolExecutor

from contextlib import closing, contextmanager

from dataclasses import asdict

from functools import partial

from pathlib import Path

from typing import Any, Callable, Iterator, Optional

from fastapi import (
    APIRouter, File, Form, HTTPException, Query, UploadFile, WebSocket, WebSocketDisconnect, status as http_status)

from fastapi.responses import FileResponse

from pydantic import BaseModel, Field

from hermes_cli import kanban_db

from hermes_cli import kanban_workflow
from hermes_cli import kanban_diagnostics as kd
from hermes_cli import kanban_db_workspace as kbw

from hermes_cli.web_read_coalescing import coalesced_read

from hermes_cli.config import get_hermes_home

from hermes_cli.swr_cache import SWRCache

from plugins.kanban.dashboard import aurora_routes as _aurora

log = logging.getLogger(__name__)

_PROJECTS_SWR_CACHE = SWRCache(
    fresh_ttl_s=15.0,
    stale_ttl_s=300.0,
    max_entries=64,
    name="kanban_projects",
)

router = APIRouter()

_BOARD_Q = Query(None, description="Kanban board slug (omit for current)")

def _ws_upgrade_authorized(ws: WebSocket) -> bool:
    """Authorize a WS upgrade via the dashboard's canonical gates, the same pair every core WS
    route runs: ``_ws_auth_ok`` (``?token=`` / ``?ticket=`` / ``?internal=``) and
    ``_ws_request_is_allowed`` (Host/Origin + loopback-peer guard)."""
    from hermes_cli import web_server_chat as _ws

    return bool(_ws._ws_auth_ok(ws)) and bool(_ws._ws_request_is_allowed(ws))

def _normalize_slug_or_400(slug: str) -> Optional[str]:
    with _value_error_400():
        return kanban_db._normalize_board_slug(slug)

@contextmanager
def _map_errors(status: int, *types: type[BaseException]) -> Iterator[None]:
    """Map the given exception types to ``HTTPException(status, str(exc))``."""
    try:
        yield
    except types as e:
        raise HTTPException(status_code=status, detail=str(e))

_value_error_400 = partial(_map_errors, 400, ValueError)  # domain-layer validation refusals

@contextmanager
def _errors_to_500(prefix: str) -> Iterator[None]:
    """Map any unexpected exception to ``500 "<prefix>: <exc>"``; HTTPExceptions pass through."""
    try:
        yield
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"{prefix}: {exc}")

def _warnings_summary_from_diagnostics(diagnostics: list[dict]) -> Optional[dict]:
    """Compact card badge summary ``{count, kinds, latest_at, highest_severity}``; None when empty."""
    if not diagnostics:
        return None
    kinds: dict[str, int] = {}
    count = latest = 0
    highest_idx, highest_sev = -1, None
    for d in diagnostics:
        n = d.get("count", 1)
        kinds[d["kind"]] = kinds.get(d["kind"], 0) + n
        count += n
        latest = max(latest, d.get("last_seen_at") or 0)
        sev = d.get("severity")
        if sev in kd.SEVERITY_ORDER and kd.SEVERITY_ORDER.index(sev) > highest_idx:
            highest_idx, highest_sev = kd.SEVERITY_ORDER.index(sev), sev
    return {"count": count, "kinds": kinds, "latest_at": latest, "highest_severity": highest_sev}

def get_board(tenant: Optional[str]=Query(None, description='Filter to a single tenant'), include_archived: bool=Query(False), board: Optional[str]=_BOARD_Q, workflow_template_id: Optional[str]=Query(None, description='Restrict to tasks using this workflow template id'), current_step_key: Optional[str]=Query(None, description='Restrict to tasks at this workflow step key'), done_limit: int=80):
    """Full board grouped by status column; omitting ``board`` uses the active board
    (``HERMES_KANBAN_BOARD`` env → on-disk ``current`` pointer → ``default``)."""
    if (res := _aurora.try_get_board(board=board, tenant=tenant, include_archived=include_archived, workflow_template_id=workflow_template_id, current_step_key=current_step_key, done_limit=done_limit)) is not None:
        return res
    raise HTTPException(status_code=503, detail='Aurora control plane is not configured; local Kanban storage has been retired')

_read_board = coalesced_read(get_board)

@router.get("/board")
async def get_board_endpoint(
    tenant: Optional[str] = Query(None, description="Filter to a single tenant"),
    include_archived: bool = Query(False),
    board: Optional[str] = _BOARD_Q,
    workflow_template_id: Optional[str] = Query(None, description="Restrict to tasks using this workflow template id"),
    current_step_key: Optional[str] = Query(None, description="Restrict to tasks at this workflow step key"),
    done_limit: int = Query(80, ge=0, description="Recent completed cards to return; 0 returns full done history"),
):
    # Resolve selection before keying so a board switch cannot join an older read.
    return await _read_board(
        tenant=tenant,
        include_archived=include_archived,
        board=board or (None if os.environ.get("HERMES_KANBAN_DB") else kanban_db.get_current_board()),
        workflow_template_id=workflow_template_id,
        current_step_key=current_step_key,
        done_limit=done_limit,
    )

@router.get('/tasks/{task_id}')
def get_task(task_id: str, board: Optional[str]=Query(None), run_state_type: Optional[str]=Query(None, description="With run_state_name: filter runs by column 'status' or 'outcome'"), run_state_name: Optional[str]=Query(None, description='With run_state_type: exact value for that run column')):
    if (res := _aurora.try_get_task(task_id, run_state_type=run_state_type, run_state_name=run_state_name)) is not None:
        return res
    raise HTTPException(status_code=503, detail='Aurora control plane is not configured; local Kanban storage has been retired')

class CreateTaskBody(BaseModel):
    title: str
    body: Optional[str] = None
    assignee: Optional[str] = None
    tenant: Optional[str] = None
    priority: int = 0
    workspace_kind: Optional[str] = None  # None = scratch, or the board project's worktree when scoped
    workspace_path: Optional[str] = None
    parents: list[str] = Field(default_factory=list)
    triage: bool = False
    idempotency_key: Optional[str] = None
    max_runtime_seconds: Optional[int] = None
    skills: Optional[list[str]] = None
    goal_mode: bool = False
    goal_max_turns: Optional[int] = None
    model_override: Optional[str] = None
    provider_override: Optional[str] = None
    reasoning_effort: Optional[str] = None  # none|minimal|…|ultra; None inherits the profile's level
    project_id: Optional[str] = None  # None inherits the board's scoped project (if any)

@router.post('/tasks')
def create_task(payload: CreateTaskBody, board: Optional[str]=Query(None)):
    if (res := _aurora.try_create_task(payload, board)) is not None:
        return res
    raise HTTPException(status_code=503, detail='Aurora control plane is not configured; local Kanban storage has been retired')

@router.get('/tasks/{task_id}/attachments')
def list_task_attachments(task_id: str, board: Optional[str]=Query(None)):
    if (res := _aurora.try_list_attachments(task_id)) is not None:
        return res
    raise HTTPException(status_code=503, detail='Aurora control plane is not configured; local Kanban storage has been retired')

@router.post('/tasks/{task_id}/attachments')
async def upload_task_attachment(task_id: str, file: UploadFile=File(...), board: Optional[str]=Query(None), uploaded_by: Optional[str]=Form(None)):
    """Store an upload under ``attachments_root(board)/<task_id>/`` (sanitised,
    collision-resolved name; ``_safe_attachment_name`` ValueError → 400) and record it."""
    raise HTTPException(status_code=409, detail='Aurora owns the Kanban board; local SQLite attachment upload is disabled.')

@router.get('/attachments/{attachment_id}')
def download_attachment(attachment_id: int, board: Optional[str]=Query(None)):
    raise HTTPException(status_code=404, detail='Aurora owns the Kanban board; local SQLite attachment download is disabled.')

@router.delete('/attachments/{attachment_id}')
def remove_attachment(attachment_id: int, board: Optional[str]=Query(None)):
    raise HTTPException(status_code=409, detail='Aurora owns the Kanban board; local SQLite attachment deletion is disabled.')

class UpdateTaskBody(BaseModel):
    status: Optional[str] = None
    assignee: Optional[str] = None
    priority: Optional[int] = None
    title: Optional[str] = None
    body: Optional[str] = None
    result: Optional[str] = None
    block_reason: Optional[str] = None
    # Handoff fields forwarded to complete_task on -> 'done' (parity with ``hermes kanban complete``).
    summary: Optional[str] = None
    metadata: Optional[dict] = None
    # In a PATCH ``None`` means "field not sent", so ``clear_*=True`` is the explicit clear signal.
    # ``reasoning_effort="none"`` is a VALUE (thinking off); it is cleared separately so
    # dropping a model override doesn't silently reset the depth.
    model_override: Optional[str] = None
    provider_override: Optional[str] = None
    clear_model_override: bool = False
    reasoning_effort: Optional[str] = None
    clear_reasoning_effort: bool = False

class BulkTaskBody(BaseModel):
    ids: list[str]
    status: Optional[str] = None
    assignee: Optional[str] = None  # "" or None = unassign
    priority: Optional[int] = None
    archive: bool = False
    result: Optional[str] = None
    summary: Optional[str] = None
    metadata: Optional[dict] = None
    reclaim_first: bool = False
    # Same semantics as UpdateTaskBody.
    model_override: Optional[str] = None
    provider_override: Optional[str] = None
    clear_model_override: bool = False
    reasoning_effort: Optional[str] = None
    clear_reasoning_effort: bool = False

@router.patch('/tasks/{task_id}')
def update_task(task_id: str, payload: UpdateTaskBody, board: Optional[str]=Query(None)):
    if (res := _aurora.try_update_task(task_id, payload)) is not None:
        return res
    raise HTTPException(status_code=503, detail='Aurora control plane is not configured; local Kanban storage has been retired')

@router.delete('/tasks/{task_id}')
def delete_task(task_id: str, board: Optional[str]=Query(None)):
    if (res := _aurora.try_delete_task(task_id)) is not None:
        return res
    raise HTTPException(status_code=503, detail='Aurora control plane is not configured; local Kanban storage has been retired')

class CommentBody(BaseModel):
    body: str
    author: Optional[str] = "dashboard"

@router.post('/tasks/{task_id}/comments')
def add_comment(task_id: str, payload: CommentBody, board: Optional[str]=Query(None)):
    if not payload.body.strip():
        raise HTTPException(status_code=400, detail='body is required')
    if (res := _aurora.try_add_comment(task_id, payload)) is not None:
        return res
    raise HTTPException(status_code=503, detail='Aurora control plane is not configured; local Kanban storage has been retired')

class LinkBody(BaseModel):
    parent_id: str
    child_id: str

@router.post('/links')
def add_link(payload: LinkBody, board: Optional[str]=Query(None)):
    if (res := _aurora.try_add_link(payload)) is not None:
        return res
    raise HTTPException(status_code=503, detail='Aurora control plane is not configured; local Kanban storage has been retired')

@router.delete('/links')
def delete_link(parent_id: str=Query(...), child_id: str=Query(...), board: Optional[str]=Query(None)):
    if (res := _aurora.try_delete_link(parent_id, child_id)) is not None:
        return res
    raise HTTPException(status_code=503, detail='Aurora control plane is not configured; local Kanban storage has been retired')

@router.post('/tasks/bulk')
def bulk_update(payload: BulkTaskBody, board: Optional[str]=Query(None)):
    """Apply the same patch to every id. Independent iteration — per-task
    failures don't abort siblings; returns per-id outcome for partials."""
    ids = [i for i in payload.ids or [] if i]
    if not ids:
        raise HTTPException(status_code=400, detail='ids is required')
    if (res := _aurora.try_bulk_update(payload, ids)) is not None:
        return res
    raise HTTPException(status_code=503, detail='Aurora control plane is not configured; local Kanban storage has been retired')

@router.get('/diagnostics')
def list_diagnostics(board: Optional[str]=_BOARD_Q, severity: Optional[str]=Query(None, description='Filter by severity: warning|error|critical')):
    """Tasks with an active diagnostic, highest severity first then most recent; also
    consumed by ``hermes kanban diagnostics`` when the dashboard runs."""
    if _aurora.is_enabled():
        return {'diagnostics': [], 'count': 0, 'source': 'aurora'}
    raise HTTPException(status_code=503, detail='Aurora control plane is not configured; local Kanban storage has been retired')

@router.get('/workers/active')
def list_active_workers(board: Optional[str]=_BOARD_Q):
    """Every running worker: an open ``task_runs`` row with a ``worker_pid`` whose
    task is ``running``. Returns ``{workers, count, checked_at}``."""
    if (res := _aurora.try_list_active_workers(board)) is not None:
        return res
    raise HTTPException(status_code=503, detail='Aurora control plane is not configured; local Kanban storage has been retired')

@router.get('/runs/{run_id}')
def get_run_endpoint(run_id: int, board: Optional[str]=_BOARD_Q):
    """``{run: {...}}`` with the same serialisation as ``GET /tasks/{id}``; 404 if unknown."""
    raise HTTPException(status_code=404, detail='Aurora owns the Kanban board; local SQLite run inspection is disabled.')

@router.get('/runs/{run_id}/inspect')
def inspect_run_endpoint(run_id: int, board: Optional[str]=_BOARD_Q):
    """Live psutil stats for a run's worker; ``{alive: false, reason}`` when unavailable and
    access-denied reported inline rather than as a 500."""
    raise HTTPException(status_code=404, detail='Aurora owns the Kanban board; local SQLite run process inspection is disabled.')

class TerminateRunBody(BaseModel):
    reason: Optional[str] = None

@router.post('/runs/{run_id}/terminate')
def terminate_run_endpoint(run_id: int, payload: TerminateRunBody, board: Optional[str]=_BOARD_Q):
    """Terminate an in-flight run via ``reclaim_task`` (same SIGTERM->SIGKILL flow, bookkeeping
    and events as ``POST /tasks/{id}/reclaim``); 409 if already ended / not reclaimable.
    """
    raise HTTPException(status_code=409, detail='Aurora owns the Kanban board; local SQLite run PID termination is disabled.')

class ReclaimBody(BaseModel):
    reason: Optional[str] = None

@router.post('/tasks/{task_id}/reclaim')
def reclaim_task_endpoint(task_id: str, payload: ReclaimBody, board: Optional[str]=Query(None)):
    """Release an active worker claim without waiting for the claim TTL
    (``hermes kanban reclaim <task_id> --reason ...``)."""
    if (res := _aurora.try_reclaim_task(task_id, payload)) is not None:
        return res
    raise HTTPException(status_code=503, detail='Aurora control plane is not configured; local Kanban storage has been retired')

class SpecifyBody(BaseModel):
    """Only the author is configurable; model + prompt come from
    ``auxiliary.triage_specifier`` in config.yaml, same as the CLI."""

    author: Optional[str] = None

@router.post('/tasks/{task_id}/specify')
def specify_task_endpoint(task_id: str, payload: SpecifyBody, board: Optional[str]=Query(None)):
    """Flesh out a triage task via the auxiliary LLM (``hermes kanban specify``). Non-OK is NOT
    an HTTP error — the UI renders the reason inline. Sync ``def`` → runs in the threadpool."""
    if _aurora.is_enabled():
        return {'ok': False, 'task_id': task_id, 'reason': 'Aurora owns the Kanban board; local SQLite specify is disabled.', 'new_title': None}
    raise HTTPException(status_code=503, detail='Aurora control plane is not configured; local Kanban storage has been retired')

class ReassignBody(BaseModel):
    profile: Optional[str] = None  # "" or None = unassign
    reclaim_first: bool = False
    reason: Optional[str] = None

@router.post('/tasks/{task_id}/reassign')
def reassign_task_endpoint(task_id: str, payload: ReassignBody, board: Optional[str]=Query(None)):
    """Reassign to another profile, optionally reclaiming first
    (``hermes kanban reassign <task_id> <profile> [--reclaim]``)."""
    if (res := _aurora.try_reassign_task(task_id, payload)) is not None:
        return res
    raise HTTPException(status_code=503, detail='Aurora control plane is not configured; local Kanban storage has been retired')

_ESTIMATE_SYSTEM_PROMPT = (
    "You estimate how much work an autonomous coding agent will spend on a "
    "kanban task. Given the task title and description, respond with STRICT "
    "JSON only (no prose, no code fence):\n"
    '{"est_tokens": <integer total tokens across the whole run>, '
    '"complexity": "S"|"M"|"L", '
    '"rationale": "<one short sentence>"}\n'
    "Base the token figure on a realistic multi-turn agent run (reading files, "
    "tool calls, edits, retries) — not a single reply. S≈small/localized, "
    "M≈multi-file, L≈broad or ambiguous. Be honest that this is a rough guess.")

class EstimateBody(BaseModel):
    title: str = ""
    body: Optional[str] = None

@router.post("/estimate")
def estimate_text_endpoint(payload: EstimateBody):
    """Estimate from raw title/body (create dialog, before a task exists)."""
    return _run_estimate(payload.title, payload.body, task_id=None)

@router.post('/tasks/{task_id}/estimate')
def estimate_task_endpoint(task_id: str, board: Optional[str]=Query(None)):
    """Estimate for an existing task; ``{ok, est_tokens, complexity, rationale, model}``."""
    if (tb := _aurora.try_get_task_title_body(task_id)) is not None:
        return _run_estimate(tb[0], tb[1], task_id=task_id)
    raise HTTPException(status_code=503, detail='Aurora control plane is not configured; local Kanban storage has been retired')

def _cap(s: Optional[str], n: int) -> str:
    s = (s or "").strip()
    return s if len(s) <= n else s[:n] + "…"

def _run_estimate(title: str, body: Optional[str], *, task_id: Optional[str]) -> dict:
    """Never raises — config/parse/API errors become ``{"ok": False, "reason"}`` so the UI renders them inline."""
    if not (title or "").strip():
        return {"ok": False, "reason": "a title is required to estimate"}
    try:
        from agent.auxiliary_client import call_llm
    except Exception:
        return {"ok": False, "reason": "auxiliary client unavailable"}
    user_msg = f"Title: {_cap(title, 400)}\n\nDescription:\n{_cap(body, 4000) or '(none)'}"
    # Headless like specify/decompose's _call_aux: without a bound affinity scope the relay-affinity
    # headers are omitted and the OpenCode Go relay answers 400 MissingSessionID (#112043). The
    # create dialog has no task yet, so it shares one stable key.
    from agent.portal_tags import get_affinity_scope, reset_affinity_scope, set_affinity_scope
    affinity_token = None if get_affinity_scope() else set_affinity_scope(f"kanban:{task_id or 'estimate'}")
    try:
        resp = call_llm(
            task="kanban_estimator",
            messages=[{"role": "system", "content": _ESTIMATE_SYSTEM_PROMPT}, {"role": "user", "content": user_msg}],
            temperature=0.0, max_tokens=300, timeout=60)
    except Exception as exc:
        return {"ok": False, "reason": f"LLM error: {type(exc).__name__}"}
    finally:
        if affinity_token is not None:
            reset_affinity_scope(affinity_token)
    try:
        raw = (resp.choices[0].message.content or "").strip()
        model = getattr(resp, "model", None)
    except Exception:
        raw, model = "", None

    # Same tolerant JSON-blob extraction the specifier uses.
    try:
        m = None if raw.lstrip().startswith("{") else re.search(r"\{.*\}", raw, re.DOTALL)
        obj = json.loads(m.group(0) if m else raw)
        parsed = obj if isinstance(obj, dict) else None
    except Exception:
        parsed = None
    if not parsed:
        return {"ok": False, "reason": "could not parse an estimate from the model"}
    try:
        est_tokens = int(parsed.get("est_tokens") or 0)
    except (TypeError, ValueError):
        est_tokens = 0
    complexity = str(parsed.get("complexity") or "").strip().upper()
    return {
        "ok": True, "est_tokens": est_tokens, "complexity": complexity if complexity in {"S", "M", "L"} else None,
        "rationale": str(parsed.get("rationale") or "").strip() or None, "model": model}

def _load_config_or_empty() -> dict:
    try:
        from hermes_cli.config import load_config
        return load_config() or {}
    except Exception:
        return {}

@router.get("/config")
def get_config():
    """Kanban dashboard preferences from the ``dashboard.kanban`` config section."""
    k_cfg = (_load_config_or_empty().get("dashboard") or {}).get("kanban") or {}
    out = {
        "default_tenant": k_cfg.get("default_tenant") or "",
        "lane_by_profile": bool(k_cfg.get("lane_by_profile", True)),
        "include_archived_by_default": bool(k_cfg.get("include_archived_by_default", False)),
        "render_markdown": bool(k_cfg.get("render_markdown", True))}
    _aurora.merge_governors_config(out)
    return out

def _configured_home_channels() -> list[dict]:
    """Every platform with a home_channel, from the live GatewayConfig (so env overlays
    like ``TELEGRAM_HOME_CHANNEL`` are honored), sorted by platform."""
    try:
        from gateway.config import load_gateway_config
        gw_cfg = load_gateway_config()
    except Exception:
        return []
    result = [
        {"platform": platform.value, "chat_id": pcfg.home_channel.chat_id,
         "thread_id": pcfg.home_channel.thread_id or "", "name": pcfg.home_channel.name or "Home"}
        for platform, pcfg in gw_cfg.platforms.items() if pcfg and pcfg.home_channel]
    result.sort(key=lambda r: r["platform"])
    return result

@router.get('/home-channels')
def get_home_channels(task_id: Optional[str]=Query(None), board: Optional[str]=Query(None)):
    """Every platform with a home channel plus whether *task_id* (if given) is
    subscribed to it; without ``task_id`` every ``subscribed`` is false."""
    homes = _configured_home_channels()
    subscribed_homes: set[tuple[str, str, str]] = set()
    return {'home_channels': [{**home, 'subscribed': (home['platform'], home['chat_id'], home['thread_id']) in subscribed_homes} for home in homes]}

@router.post('/tasks/{task_id}/home-subscribe/{platform}')
def subscribe_home(task_id: str, platform: str, board: Optional[str]=Query(None)):
    """Subscribe *task_id* to *platform*'s home channel. Idempotent at the DB
    layer; 404 when the platform has no home or the task doesn't exist."""
    raise HTTPException(status_code=409, detail='Aurora owns the Kanban board; local SQLite home-channel subscription is disabled.')

@router.delete('/tasks/{task_id}/home-subscribe/{platform}')
def unsubscribe_home(task_id: str, platform: str, board: Optional[str]=Query(None)):
    """Remove any notify subscription on *task_id* matching *platform*'s home."""
    raise HTTPException(status_code=409, detail='Aurora owns the Kanban board; local SQLite home-channel subscription is disabled.')

@router.get('/stats')
def get_stats(board: Optional[str]=Query(None)):
    """Per-status + per-assignee counts + oldest-ready age (HUD and router profiles)."""
    if (res := _aurora.try_get_stats(board)) is not None:
        return res
    raise HTTPException(status_code=503, detail='Aurora control plane is not configured; local Kanban storage has been retired')

@router.get('/assignees')
def get_assignees(board: Optional[str]=Query(None)):
    """Union of on-disk profiles and assignees used on the board, so a fresh
    profile appears in the picker before it has any task."""
    if (res := _aurora.try_get_assignees(board)) is not None:
        return res
    raise HTTPException(status_code=503, detail='Aurora control plane is not configured; local Kanban storage has been retired')

@router.get('/tasks/{task_id}/log')
def get_task_log(task_id: str, tail: Optional[int]=Query(None, ge=1, le=2000000), board: Optional[str]=Query(None)):
    """Worker stdout/stderr log. ``tail`` caps the response bytes; 404 if the
    task never spawned. On-disk log rotates at 2 MiB with one ``.log.1`` kept."""
    if (res := _aurora.try_get_task_log(task_id)) is not None:
        return res
    raise HTTPException(status_code=503, detail='Aurora control plane is not configured; local Kanban storage has been retired')

@router.post('/dispatch')
def dispatch(dry_run: bool=Query(False), max_n: int=Query(8, alias='max'), board: Optional[str]=Query(None)):
    """Dispatch nudge so the UI doesn't wait out the 60 s dispatcher tick."""
    if _aurora.is_enabled():
        return {'spawned': [], 'skipped': [], 'source': 'aurora'}
    raise HTTPException(status_code=503, detail='Aurora control plane is not configured; local Kanban storage has been retired')

@router.get("/model-options")
def model_options():
    """Providers + curated models for the override dropdown via ``inventory.build_models_payload``
    (same substrate as the Models page) so it can't offer a pair Hermes rejects. Skips pricing
    and custom-provider probes: a slow/offline local endpoint must not hang the drawer."""
    try:
        from hermes_cli.inventory import build_models_payload, load_picker_context

        payload = build_models_payload(
            load_picker_context(), explicit_only=True, canonical_order=True, probe_custom_providers=False)
        return {
            "providers": [
                {"slug": row.get("slug", ""), "label": row.get("label") or row.get("slug", ""),
                 "models": list(row.get("models") or [])}
                for row in payload.get("providers", [])
                if row.get("models")]}
    except Exception:
        log.exception("kanban model-options failed")
        return {"providers": []}  # empty catalog → the UI falls back to a free-text input

class CreateBoardBody(BaseModel):
    slug: str
    name: Optional[str] = None
    description: Optional[str] = None
    icon: Optional[str] = None
    color: Optional[str] = None
    default_workdir: Optional[str] = None
    # Project (id or slug) scoping the board: default_workdir mirrors its primary repo, tasks inherit it.
    project_id: Optional[str] = None
    switch: bool = False

class RenameBoardBody(BaseModel):
    name: Optional[str] = None
    description: Optional[str] = None
    icon: Optional[str] = None
    color: Optional[str] = None
    # For both fields: ``None`` = leave unchanged; "" = clear; value = validate/resolve + set.
    default_workdir: Optional[str] = None
    project_id: Optional[str] = None

class ExportBoardBody(BaseModel):
    output: str = ""  # empty → staging path under the kanban root
    attachments: bool = True
    logs: bool = False

class ImportBoardBody(BaseModel):
    archive: str  # path to a board .tar.gz on the backend's filesystem
    slug: Optional[str] = None  # override the archive's slug; collisions auto-suffix
    switch: bool = False

def _default_workspace_kind(board: dict[str, Any]) -> str:
    """Recommend a non-destructive task workspace from board metadata."""
    workdir = str(board.get("default_workdir") or "").strip()
    if not workdir:
        return "scratch"
    try:
        return "worktree" if kbw._git_toplevel(Path(workdir)) else "dir"
    except (OSError, ValueError):
        return "dir"

def _compute_kanban_projects() -> dict[str, Any]:
    with _errors_to_500("failed to list projects"):
        from hermes_cli import projects_db as pdb
        with pdb.connect_closing() as pconn:
            projects = pdb.list_projects(pconn, include_archived=False)
    return {"projects": [
        {"id": p.id, "slug": p.slug, "name": p.name,
         "primary_path": p.primary_path or "", "icon": p.icon or "", "color": p.color or ""}
        for p in projects]}

@router.get("/projects")
def list_kanban_projects():
    """Live (non-archived) projects available for board scoping."""
    if _aurora.is_enabled():
        return _PROJECTS_SWR_CACHE.get_or_compute(str(get_hermes_home()), _compute_kanban_projects)
    return _compute_kanban_projects()

@router.get('/boards')
def list_boards(include_archived: bool=Query(False)):
    """Every board on disk with task counts and the active slug."""
    if (res := _aurora.try_list_boards(kanban_db.get_current_board())) is not None:
        return res
    raise HTTPException(status_code=503, detail='Aurora control plane is not configured; local Kanban storage has been retired')

@router.post('/boards')
def create_board_endpoint(payload: CreateBoardBody):
    """Create a board. Idempotent — ``slug`` collision returns the existing one."""
    raise HTTPException(status_code=409, detail='Aurora owns the Kanban board; local SQLite board creation is disabled.')

@router.patch('/boards/{slug}')
def rename_board(slug: str, payload: RenameBoardBody):
    """Update display metadata / default workdir / project scope (slug is immutable)."""
    raise HTTPException(status_code=409, detail='Aurora owns the Kanban board; local SQLite board metadata mutation is disabled.')

@router.delete('/boards/{slug}')
def delete_board(slug: str, delete: bool=Query(False, description='Hard-delete instead of archive')):
    """Archive (default) or hard-delete a board."""
    raise HTTPException(status_code=409, detail='Aurora owns the Kanban board; local SQLite board deletion is disabled.')

@router.post('/boards/{slug}/export')
async def export_board_endpoint(slug: str, body: ExportBoardBody):
    """Write ``slug`` to a portable archive; return the path written."""
    raise HTTPException(status_code=409, detail='Aurora owns the Kanban board; local SQLite board export is disabled.')

@router.post('/boards/import')
async def import_board_endpoint(body: ImportBoardBody):
    """Import a board archive as a NEW board; return the landed board."""
    raise HTTPException(status_code=409, detail='Aurora owns the Kanban board; local SQLite board import is disabled.')

@router.post('/boards/{slug}/switch')
def switch_board(slug: str):
    """Persist ``slug`` as the active board for CLI / slash-command parity
    (dashboard users pick boards client-side via localStorage)."""
    if _aurora.is_enabled():
        normed = _normalize_slug_or_400(slug) or kanban_db.DEFAULT_BOARD
        return {'current': normed, 'source': 'aurora'}
    raise HTTPException(status_code=503, detail='Aurora control plane is not configured; local Kanban storage has been retired')

class DescribeBody(BaseModel):
    description: Optional[str] = None  # explicit user-authored text

class DescribeAutoBody(BaseModel):
    overwrite: bool = False

@router.get("/profiles")
def list_profile_roster():
    """Every installed profile with its description (profiles without one are
    still routable on name alone, just less precisely)."""
    with _errors_to_500("failed to list profiles"):
        from hermes_cli import profiles as profiles_mod
        profiles = profiles_mod.list_profiles()
    return {"profiles": [
        {"name": p.name, "is_default": bool(p.is_default), "model": p.model or "", "provider": p.provider or "",
         "description": p.description or "", "description_auto": bool(p.description_auto),
         "skill_count": int(p.skill_count or 0)}
        for p in profiles]}

@router.patch("/profiles/{profile_name}")
def update_profile_description(profile_name: str, payload: DescribeBody):
    """Set (``description_auto: false`` so the auto-describer won't overwrite it
    without ``--overwrite``) or clear (empty string) a profile's description."""
    with _errors_to_500("failed to update profile"):
        from hermes_cli import profiles as profiles_mod
        canon = profiles_mod.normalize_profile_name(profile_name)
        if canon == "default":
            from hermes_constants import get_hermes_home  # type: ignore
            profile_dir = Path(get_hermes_home())
        else:
            profile_dir = profiles_mod.get_profile_dir(canon)
        if not profile_dir.is_dir():
            raise HTTPException(status_code=404, detail=f"profile '{profile_name}' not found")
        text = (payload.description or "").strip()
        profiles_mod.write_profile_meta(profile_dir, description=text, description_auto=False)
    return {"ok": True, "profile": canon, "description": text}

@router.post("/profiles/{profile_name}/describe-auto")
def auto_describe_profile(profile_name: str, payload: DescribeAutoBody):
    """``hermes profile describe <name> --auto``: persist with ``description_auto: true``.
    Non-OK outcomes are NOT HTTP errors — the UI renders the reason inline."""
    with _errors_to_500("describer crashed"):
        from hermes_cli import profile_describer
        outcome = profile_describer.describe_profile(profile_name, overwrite=bool(payload.overwrite))
    return {"ok": bool(outcome.ok), "profile": outcome.profile_name, "reason": outcome.reason, "description": outcome.description}

class DecomposeBody(BaseModel):
    author: Optional[str] = None

@router.post('/tasks/{task_id}/decompose')
def decompose_task_endpoint(task_id: str, payload: DecomposeBody, board: Optional[str]=Query(None)):
    """Fan a triage task out into child tasks via the auxiliary LLM (``hermes kanban decompose``).
    Non-OK is NOT an HTTP error. Sync ``def`` → runs in the threadpool."""
    if _aurora.is_enabled():
        return {'ok': False, 'task_id': task_id, 'reason': 'Aurora owns the Kanban board; local SQLite decompose is disabled.', 'fanout': False, 'child_ids': [], 'new_title': None}
    raise HTTPException(status_code=503, detail='Aurora control plane is not configured; local Kanban storage has been retired')

class OrchestrationSettingsBody(BaseModel):
    orchestrator_profile: Optional[str] = None
    default_assignee: Optional[str] = None
    auto_decompose: Optional[bool] = None
    auto_promote_children: Optional[bool] = None

_PROFILE_SETTINGS = ("orchestrator_profile", "default_assignee")

@router.get("/workflow")
def get_workflow():
    """Board columns (order, label, icon, drag target) and the manual move
    allow-list. Every board uses the default workflow today; per-board
    workflows (``board.json``) arrive in a later phase behind this same shape."""
    return kanban_workflow.DEFAULT_WORKFLOW.to_dict()

@router.get("/orchestration")
def get_orchestration_settings():
    """Current orchestration knobs from config.yaml plus the resolved effective
    values. An unset/unknown profile resolves to the active profile here; the
    decomposer prefers the root card's assignee in that case and uses the active
    profile only for cards with no assignee."""
    cfg = _load_config_or_empty()
    kanban_cfg = (cfg.get("kanban") or {}) if isinstance(cfg, dict) else {}
    explicit = {k: (kanban_cfg.get(k) or "").strip() for k in _PROFILE_SETTINGS}
    resolved = dict(explicit)
    try:
        from hermes_cli import profiles as profiles_mod
        active_default = profiles_mod.get_active_profile_name() or "default"
        for k, v in explicit.items():
            if not v or not profiles_mod.profile_exists(v):
                resolved[k] = active_default
    except Exception:
        active_default = "default"
        resolved = {k: v or active_default for k, v in resolved.items()}
    return {
        "orchestrator_profile": explicit["orchestrator_profile"],
        "default_assignee": explicit["default_assignee"],
        "auto_decompose": bool(kanban_cfg.get("auto_decompose", True)),
        "auto_promote_children": bool(kanban_cfg.get("auto_promote_children", True)),
        "resolved_orchestrator_profile": resolved["orchestrator_profile"],
        "resolved_default_assignee": resolved["default_assignee"],
        "active_profile": active_default}

def _validated_profile_name(raw: Optional[str], profiles_mod) -> str:
    """Strip a profile name; 400 if non-empty and unknown. Fails open when the lookup itself errors."""
    name = (raw or "").strip()
    if name and profiles_mod is not None:
        try:
            exists = profiles_mod.profile_exists(name)
        except Exception:
            exists = True
        if not exists:
            raise HTTPException(status_code=400, detail=f"profile '{name}' does not exist")
    return name

@router.put("/orchestration")
def set_orchestration_settings(payload: OrchestrationSettingsBody):
    """Update orchestration knobs in config.yaml. Only fields explicitly passed
    are written; empty profile strings clear the override."""
    with _errors_to_500("failed to load config"):
        from hermes_cli.config import load_config, save_config
        cfg = load_config() or {}
    kanban_section = cfg.setdefault("kanban", {})
    if not isinstance(kanban_section, dict):
        kanban_section = cfg["kanban"] = {}
    try:
        from hermes_cli import profiles as profiles_mod
    except Exception:
        profiles_mod = None  # type: ignore
    # Field order == write order (profiles validated first, then the booleans).
    for key, value in payload.model_dump(exclude_none=True).items():
        kanban_section[key] = _validated_profile_name(value, profiles_mod) if key in _PROFILE_SETTINGS else bool(value)
    with _errors_to_500("failed to save config"):
        save_config(cfg)
    return get_orchestration_settings()  # callers re-render from the resolved state

@router.websocket('/events')
async def stream_events(ws: WebSocket):
    if not _ws_upgrade_authorized(ws):
        await ws.close(code=http_status.WS_1008_POLICY_VIOLATION)
        return
    await ws.accept()
    if await _aurora.try_stream_events(ws):
        return
    await ws.close(code=1013, reason='Aurora control plane is not configured; local Kanban storage is retired')
