"""Session dashboard routes.

Three routers because global route order matters: ``list_router`` (GET
/api/sessions) mounts before the profiles ``sessions_router``, ``search_router``
right after it, ``manage_router`` (mutation/detail) much later.  web_server-owned
helpers are reached via the late-binding seam so monkeypatching keeps working.
"""

import asyncio
import functools
import inspect
import json
import re
import sqlite3
import time
from pathlib import Path
from typing import Callable, List, Optional

from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.encoders import jsonable_encoder
from fastapi.responses import StreamingResponse

from hermes_cli.session_listing import automated_listing_exclusion, stamp_automated, subagent_listing_scope
from hermes_cli.session_list_flight import SESSION_LIST_CACHE, data_stamp
from hermes_cli.web_deps import late
from hermes_cli.web_read_coalescing import coalesced_read
from hermes_cli.web_thread_lanes import lane_runner, run_in_lane
from hermes_cli import loop_accounting as _la  # [daveey] per-route pass accounting
from hermes_cli.web_json_response import encoded_in_thread, native_json_response, per_request_response
from hermes_cli.kanban_session_activity import annotate_kanban_activity as _raw_annotate_kanban_activity, session_tasks as session_kanban_tasks
from hermes_cli.cron_session_activity import annotate_cron_activity as _raw_annotate_cron_activity
from hermes_cli.goal_session_activity import annotate_goal_activity as _raw_annotate_goal_activity
from hermes_cli.process_session_activity import annotate_background_activity as _raw_annotate_background_activity, stop_session_process
from hermes_cli.subagent_session_activity import annotate_subagent_activity as _raw_annotate_subagent_activity
from hermes_cli.turn_session_activity import annotate_turn_activity as _raw_annotate_turn_activity
from hermes_cli.review_session_activity import annotate_review_wait as _raw_annotate_review_wait
from hermes_cli.kanban_annotation_facts import best_effort as _best_effort
# [daveey] Optional enrichment: an unavailable fact projection never fails the list/sidebar (see best_effort).
annotate_kanban_activity = _best_effort(_raw_annotate_kanban_activity, "kanban")
annotate_cron_activity = _best_effort(_raw_annotate_cron_activity, "cron")
annotate_goal_activity = _best_effort(_raw_annotate_goal_activity, "goal")
annotate_background_activity = _best_effort(_raw_annotate_background_activity, "background")
annotate_subagent_activity = _best_effort(_raw_annotate_subagent_activity, "subagent")
annotate_turn_activity = _best_effort(_raw_annotate_turn_activity, "turn")
annotate_review_wait = _best_effort(_raw_annotate_review_wait, "review")
from hermes_cli.web_server_gateway import _strip_session_list_rows
from hermes_cli.web_server_sessions import _session_latest_descendant
from hermes_cli.web_models import (
    BackgroundProcessStop, BulkDeleteSessions, SessionImport, SessionMute, SessionOwnerBackfill, SessionPrune,
    SessionRename, SessionStripeReport)
from hermes_cli.web_routers._common import (
    CORRUPT_STORE_DETAIL, corrupt_store_as_status, log as _log, destructive_profile, http_failure,
)
from hermes_state import is_malformed_db_error
from hermes_state_errors import SessionActiveWriteGuardError, StateDbReplacedError, is_transient_sqlite_error
from hermes_state_health import STORAGE_CORRUPT, note_storage_error, storage_state

list_router = APIRouter()
search_router = APIRouter()
manage_router = APIRouter()

_cron_default_profile = late("_cron_default_profile", "hermes_cli.web_server_cron")
_cron_profile_home = late("_cron_profile_home", "hermes_cli.web_server_cron")
_open_session_db_for_profile = late("_open_session_db_for_profile", "hermes_cli.web_server_sessions")
_session_db_path_for_profile = late("_session_db_path_for_profile", "hermes_cli.web_server_sessions")

_NOT_FOUND = "Session not found"

# CRITICAL — every literal-path route on ``manage_router`` MUST be declared
# BEFORE the templated ``/api/sessions/{session_id}`` family. Starlette matches
# in registration order and ``{session_id}`` is unconstrained, so e.g.
# ``DELETE /api/sessions/empty`` would otherwise be taken as "the session with
# id 'empty'" (404, or worse, deleting the wrong row). Move the block as a unit.

# Stream-safe import: FastAPI otherwise buffers an arbitrarily large JSON body
# before SessionDB can enforce its own per-session and transaction limits.
_SESSION_IMPORT_MAX_BYTES = 25 * 1024 * 1024


async def _read_session_import_body(request: Request) -> bytes:
    body = bytearray()
    async for chunk in request.stream():
        if len(body) + len(chunk) > _SESSION_IMPORT_MAX_BYTES:
            raise HTTPException(status_code=413, detail="Session import payload is too large")
        body.extend(chunk)
    return bytes(body)


# Prune filters forwarded to SessionDB; string filters map "" -> None.
_PRUNE_STR_FILTERS = (
    "source", "title_like", "end_reason", "cwd_prefix", "model_like", "provider",
    "user_id", "chat_id", "chat_type", "branch_like")
_PRUNE_NUM_FILTERS = (
    "min_messages", "max_messages", "min_tokens", "max_tokens", "min_cost", "max_cost",
    "min_tool_calls", "max_tool_calls")


_PRUNE_ROW_KEYS = ("id", "source", "title", "model", "started_at", "last_active", "message_count")


def _prune_sessions(body: SessionPrune):
    """Delete ended sessions matching filters (mirrors `hermes sessions prune`)."""
    from hermes_cli.config import get_hermes_home
    has_window = body.started_before is not None or body.started_after is not None
    if body.older_than_days is not None and body.older_than_days < 1 and not has_window:
        raise HTTPException(status_code=400, detail="older_than_days must be >= 1")
    # Mirror the CLI: the implicit 90-day cutoff only applies to a truly bare
    # prune. Any attribute filter suppresses it unless older_than_days was
    # explicitly sent.
    attr_filters_set = any(
        getattr(body, f) is not None for f in _PRUNE_STR_FILTERS + _PRUNE_NUM_FILTERS)
    effective_older_than = body.older_than_days
    if has_window or (attr_filters_set and "older_than_days" not in body.model_fields_set):
        effective_older_than = None
    profile_home = _cron_profile_home(body.profile)[1] if body.profile else get_hermes_home()
    db = _open_session_db_for_profile(body.profile, read_only=body.dry_run)
    try:
        filters = {
            "older_than_days": effective_older_than, "started_before": body.started_before,
            "started_after": body.started_after,
            "archived": None if body.include_archived else False,
            **{f: (getattr(body, f) or None) for f in _PRUNE_STR_FILTERS},
            **{f: getattr(body, f) for f in _PRUNE_NUM_FILTERS}}
        skipped_open = db.count_open_prune_matches(**filters)
        if body.dry_run:
            # Same whole-lineage selection prune_sessions applies, so the preview lists what it deletes.
            rows = db.list_prune_candidates(**filters, whole_lineages=True)
            return {
                "ok": True,
                "removed": 0,
                "matched": len(rows),
                "skipped_open": skipped_open,
                # Rows are ordered by last activity, not creation time.
                "oldest_last_active": rows[0]["last_active"] if rows else None,
                "newest_last_active": rows[-1]["last_active"] if rows else None,
                "oldest_started_at": min(r["started_at"] for r in rows) if rows else None,
                "newest_started_at": max(r["started_at"] for r in rows) if rows else None,
                "sessions": [{k: r.get(k) for k in _PRUNE_ROW_KEYS} for r in rows]}
        sessions_dir = profile_home / "sessions"
        removed = db.prune_sessions(
            sessions_dir=sessions_dir if sessions_dir.exists() else None,
            exclude_active_write_guards=True, **filters)
        return {"ok": True, "removed": removed, "skipped_open": skipped_open}
    finally:
        db.close()


_ACTIVE_WINDOW_S = 300


def _csv(value: Optional[str]) -> list[str]:
    """Split a comma-separated query param into stripped, non-empty items."""
    return [s.strip() for s in (value or "").split(",") if s.strip()]


def _is_active(row: dict, now: float) -> bool:
    return (
        row.get("ended_at") is None
        and (now - row.get("last_active", row.get("started_at", 0))) < _ACTIVE_WINDOW_S)


def _with_db(profile: Optional[str], fn: Callable, *, read_only: bool):
    """Run ``fn(db)`` on the profile's session DB: a lent read-only handle (given back, never closed), or a
    writable one that is always closed.

    [daveey] Read-only: every ``GET /api/sessions/{id}/messages`` (and each ``after_id`` delta a
    ``sessions.moved`` push triggers) opened a fresh ``SessionDB(read_only=True)``, whose first statement parses
    the whole schema (49 triggers on the hub, 1.3-1.4 ms) before the read itself. ``lend`` reuses an idle handle
    only while it reads the same file, WAL generation and ``schema_version`` it was opened on, so it is exactly
    what a fresh open would return; a miss opens through ``_open_session_db_for_profile`` with its unchanged
    checks (uninitialized store, declared-schema probe, browse drift catch-up, structured 503s)."""
    if read_only:
        from hermes_state_kept_reader import lend

        opener = lambda: _open_session_db_for_profile(profile, read_only=True)
        try:
            db_path = _session_db_path_for_profile(profile)
        except Exception:  # health: allow BLE001 -- the opener below raises the same refusal (unknown profile: 404)
            db_path = None
        if db_path is None:
            db = opener()
            try:
                return fn(db)
            finally:
                db.close()
        with lend(db_path, opener) as db:
            return fn(db)

    def run():
        db = _open_session_db_for_profile(profile, read_only=False)
        try:
            return fn(db)
        finally:
            db.close()
    from hermes_cli.web_server_sessions import _with_session_maintenance
    return _with_session_maintenance(profile, run)


def _serving_profile(profile: Optional[str]) -> str:
    """The profile name rows are stamped with: the requested one, else the
    serving process's own — so default-profile rows never circulate unowned."""
    return _cron_profile_home(profile)[0] if profile else _cron_default_profile()


def _resolve_session_id(db, session_id: str) -> Optional[str]:
    """Resolve *session_id*; a corrupt store (prefix scan raises "malformed") is
    reported as 503 with the actual problem instead of a misleading 404."""
    try:
        return db.resolve_session_id(session_id)
    except sqlite3.DatabaseError as exc:
        if getattr(exc, "hermes_read_corrupt_unconfirmed", False):
            from hermes_cli.web_routers._common import corrupt_store_status
            raise corrupt_store_status(db.db_path, exc) from exc
        if not is_malformed_db_error(exc):
            raise
        _log.error("state.db is corrupt while resolving session %s: %s", session_id, exc)
        raise HTTPException(
            status_code=503,
            detail=(
                "Session store is corrupt (database disk image is malformed). "
                "Sessions cannot be read until it is repaired — run "
                "`hermes doctor` for diagnosis."),
        ) from exc
    except StateDbReplacedError:
        # RuntimeError family, not sqlite3: same 503 payload as the analytics reads (#110054).
        with corrupt_store_as_status(db.db_path):
            raise


@_la.accounted("route/sessions.kanban_tasks")
def _session_kanban_tasks_read(ids: str):
    """Open, blocked and review kanban cards that any of the comma-separated
    session ``ids`` (one compression lineage) created or shepherds, across every
    board — the cards behind the sidebar row's kanban counts. Lets the desktop
    list them for the open chat without loading the whole board. [daveey]"""
    wanted = [s.strip() for s in ids.split(",") if s.strip()][:50]
    # The Desktop linked-card strip: serve the last remote-links projection rather than wait on a rebuild.
    from hermes_cli.fact_remote_links import LinksUnavailable
    try:
        return {"tasks": session_kanban_tasks(wanted, stale_ok=True)}
    except LinksUnavailable as exc:
        # [daveey] An unavailable links projection is a retryable dependency outage, not a server fault and
        # never a successful empty list: honest 503 (the strip keeps its last cards), not a 500 traceback.
        raise HTTPException(status_code=503, detail="remote links unavailable", headers={"Retry-After": "5"}) from exc


# Identical in-flight ``ids`` share one kanban-lane read (a Desktop poll burst). Distinct ``ids`` still
# reach the lane so its size and queue deadline stay the bottleneck, not a second coalescer cap. [daveey]
_session_kanban_tasks_admitted = coalesced_read(
    _session_kanban_tasks_read, admission_key=lambda args: args["ids"], max_concurrent=64, overflow_to_runner=True,
    thread_runner=lane_runner("kanban"))


@list_router.get("/api/session-kanban-tasks")
async def get_session_kanban_tasks(request: Request, ids: str = Query(..., max_length=4000)):
    # Reads every board's linked cards: the kanban lane, so a slow board holds neither the shared pool nor the
    # threads of the session lists. Coalesced waiters share one worker; disconnect of one must not cancel it
    # (``coalesced_read`` shields). Lane queue deadline still applies inside ``lane_runner``. [daveey]
    _ = request
    return await _session_kanban_tasks_admitted(ids)


# ``le=100`` on limit: an unbounded limit lets one request drag every session
# row (plus correlated-subquery preview work) out of SQLite in a single hit.
def get_sessions(
    limit: int = Query(20, ge=0, le=100), offset: int = Query(0, ge=0), min_messages: int = 0,
    archived: str = "exclude", order: str = "created", source: str | None = None, sources: str | None = None,
    exclude_sources: str | None = None, cwd_prefix: str | None = None, full: bool = False,
    automated: str = "include", profile: Optional[str] = None):
    """List sessions.

    ``automated=exclude`` leaves out the rows this store's ``sessions.automated_sources`` /
    ``interactive_sources`` policy marks automated, before paging and in ``total``.

    ``order=recent`` sorts by latest activity across the compression chain, so
    a long-running chat stays on page one after it auto-compresses onto a fresh
    id.  Rows omit ``system_prompt`` / ``model_config`` unless ``full=1``.
    """
    if archived not in ("exclude", "only", "include"):
        raise HTTPException(
            status_code=400, detail="archived must be one of: exclude, only, include")
    if order not in ("created", "recent"):
        raise HTTPException(status_code=400, detail="order must be one of: created, recent")
    if automated not in ("include", "exclude"):
        raise HTTPException(status_code=400, detail="automated must be one of: include, exclude")
    # ``profile`` stays last: the cache key and the payload both read this tuple by position.
    args = (limit, offset, min_messages, archived, order, source, sources, exclude_sources, cwd_prefix, full,
            automated, profile)
    from hermes_cli.aurora_sessions import is_aurora_sessions_enabled
    if is_aurora_sessions_enabled():
        return _list_sessions_payload(*args)
    try:
        db_path = _session_db_path_for_profile(profile)
    except HTTPException:  # an unknown profile: the uncached path raises the same 400/404
        return _list_sessions_payload(*args)
    # Identical concurrent calls (a Desktop reconnect fans out ~15) share one computation, and a result is
    # reused for a moment while state.db is unchanged (session_list_flight; t_01a19f5af20a19f6). [daveey]
    return SESSION_LIST_CACHE.get(
        (str(db_path),) + args, data_stamp(db_path), lambda: _list_sessions_payload(*args))


def _sessions_admission_group(args: dict) -> tuple:
    """Group /api/sessions admission by (profile, view filters) rather than profile alone.

    Desktop polls several distinct /api/sessions views concurrently for the same profile
    (interactive recents, cron runs, archived). Grouping only by ``profile`` serialized
    every distinct view behind one Semaphore(1) slot even while ``sessions`` lane threads
    sat idle. Identical calls still coalesce into one worker; distinct views run in
    parallel up to ``max_concurrent=4``.
    """
    return (
        args["profile"],
        args["source"],
        args["sources"],
        args["exclude_sources"],
        args["archived"],
        args["automated"],
        args["order"],
        args["cwd_prefix"],
    )


# Queue expensive list contenders before consuming the shared HTTP worker pool.
# The body is JSON-encoded in the worker thread (web_json_response), never on the loop. [daveey]
_sessions_admitted = coalesced_read(
    encoded_in_thread(get_sessions), admission_key=_sessions_admission_group, max_concurrent=4,
    thread_runner=lane_runner("sessions"))


def _peek_sessions(arguments):
    from hermes_cli.aurora_sessions import is_aurora_sessions_enabled
    if is_aurora_sessions_enabled():
        return False, None
    try:
        db_path = _session_db_path_for_profile(arguments["profile"])
    except HTTPException:
        return False, None  # normal implementation retains the validation error
    return SESSION_LIST_CACHE.peek((str(db_path), *arguments.values()), data_stamp(db_path))


def _peek_sessions_encoded(arguments):
    hit, value = _peek_sessions(arguments)
    return hit, (native_json_response(value) if hit else value)


@functools.wraps(_sessions_admitted)
async def _sessions_http(*args, **kwargs):
    from starlette.concurrency import run_in_threadpool
    bound = inspect.signature(get_sessions).bind(*args, **kwargs)
    bound.apply_defaults()
    hit, value = await run_in_threadpool(_peek_sessions_encoded, bound.arguments)
    if hit:
        return per_request_response(value)
    return per_request_response(await _sessions_admitted(*args, **kwargs))


list_router.add_api_route("/api/sessions", _sessions_http, methods=["GET"])


def _list_sessions_aurora(
    limit, offset, min_messages, archived, order, source, sources, exclude_sources, cwd_prefix, full,
    automated, profile,
) -> Optional[dict]:
    """Serve ``GET /api/sessions`` directly from Aurora control plane (returns None to fall back to SQLite)."""
    from hermes_cli import aurora_sessions
    from hermes_cli.session_listing import automated_session_sources

    if not aurora_sessions.is_aurora_sessions_enabled():
        return None
    row_profile = _cron_profile_home(profile)[0] if profile else _cron_default_profile()
    profile_home = _history_profile_home(profile)
    source_list = _csv(sources) or None
    exclude_list = _csv(exclude_sources) or []
    if automated == "exclude":
        auto_sources = automated_session_sources(profile_home)
        if auto_sources:
            exclude_list = sorted({*exclude_list, *auto_sources})
    include_subagents, scoped_exclude = subagent_listing_scope(
        profile_home, source=source or None, sources=source_list, exclude_sources=exclude_list or None,
    )
    try:
        res = aurora_sessions.list_sessions(
            profile_name=row_profile,
            archived=archived,
            order=order,
            offset=offset,
            limit=limit,
            min_messages=max(0, min_messages),
            source=source or None,
            sources=source_list,
            exclude_sources=scoped_exclude or None,
            cwd_prefix=cwd_prefix or None,
            include_children=False,
            include_subagents=include_subagents,
            full=full,
        )
    except aurora_sessions.AuroraSessionsError as exc:
        _log.warning("GET /api/sessions Aurora read failed, falling back to SQLite: %s", exc)
        return None

    sessions = res["sessions"]
    for s in sessions:
        s["profile"] = row_profile
        s["is_default_profile"] = row_profile == "default"
    stamp_automated(sessions, profile_home)
    if not full:
        _strip_session_list_rows(sessions)
    annotate_kanban_activity(sessions, display=True)
    annotate_goal_activity(sessions)
    annotate_cron_activity(sessions)
    annotate_background_activity(sessions)
    annotate_turn_activity(sessions)
    annotate_subagent_activity(sessions)
    annotate_review_wait(sessions)
    return {
        "sessions": sessions,
        "total": res["total"],
        "limit": limit,
        "offset": offset,
        "storage": {},
    }


def _list_sessions_payload(
    limit, offset, min_messages, archived, order, source, sources, exclude_sources, cwd_prefix, full,
    automated, profile,
) -> dict:
    """The ``GET /api/sessions`` body for already-validated params (uncached)."""
    aurora_body = _list_sessions_aurora(
        limit, offset, min_messages, archived, order, source, sources, exclude_sources, cwd_prefix, full,
        automated, profile,
    )
    if aurora_body is not None:
        return aurora_body
    profile_name = _cron_profile_home(profile)[0] if profile else None
    from hermes_cli.web_read_stages import read_phase
    try:
        with read_phase("sessions_db_open"):
            db = _open_session_db_for_profile(profile, read_only=True)
        try:
            min_message_count = max(0, min_messages)
            archived_only = archived == "only"
            include_archived = archived == "include"
            # Source scoping: the desktop splits recents (exclude=cron) from
            # the cron-jobs section (source=cron) into two independent lists.
            source_list = _csv(sources)
            include_subagents, exclude_list = subagent_listing_scope(
                Path(db.db_path).parent, source=source or None, sources=source_list or None,
                exclude_sources=_csv(exclude_sources) or None)
            excluded_pairs = None
            if automated == "exclude":
                skip, automated_sources, excluded_pairs = automated_listing_exclusion(Path(db.db_path).parent, db)
                if skip:
                    skipped = profile_name or _cron_default_profile()
                    return {"sessions": [], "total": 0, "limit": limit, "offset": offset, "storage": (
                        {skipped: STORAGE_CORRUPT} if storage_state(db.db_path) == STORAGE_CORRUPT else {})}
                exclude_list = sorted({*(exclude_list or []), *automated_sources})
            scope = dict(
                source=source or None, sources=source_list or None,
                exclude_sources=exclude_list or None, cwd_prefix=(cwd_prefix or None),
                min_message_count=min_message_count, include_archived=include_archived,
                archived_only=archived_only, include_subagents=include_subagents)
            if excluded_pairs:
                scope["exclude_source_pairs"] = excluded_pairs
            with read_phase("sessions_list_query"):
                sessions = db.list_sessions_rich(
                    limit=limit,
                    offset=offset,
                    order_by_last_active=order == "recent",
                    # Skip the system_prompt blob inside SQLite too (pairs with
                    # _strip_session_list_rows below).
                    compact_rows=not full,
                    include_pinned=True,
                    **scope)
            with read_phase("sessions_count_query"):
                total = db.session_count(exclude_children=True, **scope)
            now = time.time()
            row_profile = profile_name or _cron_default_profile()
            for s in sessions:
                s["is_active"] = _is_active(s, now)
                s["profile"] = row_profile
                s["is_default_profile"] = row_profile == "default"
                # SQLite stores the flags as 0/1; expose real JSON booleans.
                s["archived"] = bool(s.get("archived"))
                s["pinned"] = bool(s.get("pinned"))
            stamp_automated(sessions, Path(db.db_path).parent)
            if not full:
                _strip_session_list_rows(sessions)
            with read_phase("sessions_annotate_kanban"):
                annotate_kanban_activity(sessions, display=True)
            with read_phase("sessions_annotate_other"):
                annotate_goal_activity(sessions)
                annotate_cron_activity(sessions)
                annotate_background_activity(sessions)
                annotate_turn_activity(sessions)
                annotate_subagent_activity(sessions)
                annotate_review_wait(sessions)
            # ``storage`` tells an empty page apart from an unreadable store (#72046); same
            # ``{profile: "corrupt"}`` shape as the /api/profiles/sessions* lists.
            storage = {row_profile: STORAGE_CORRUPT} if storage_state(db.db_path) == STORAGE_CORRUPT else {}
            return {"sessions": sessions, "total": total, "limit": limit, "offset": offset,
                    "storage": storage}
        finally:
            db.close()
    except HTTPException:
        raise
    except sqlite3.OperationalError as exc:
        _log.exception("GET /api/sessions failed")
        # 503, not 500: the store is busy, not gone — the desktop keeps its
        # sidebar instead of reading a 500 as an authoritative empty list.
        transient = is_transient_sqlite_error(exc)
        raise HTTPException(
            status_code=503 if transient else 500,
            detail=(
                "Session store is busy (disk I/O or lock). Retry; the list was not cleared."
                if transient
                else "Internal server error"),
        ) from exc
    except sqlite3.DatabaseError as exc:
        if getattr(exc, "hermes_read_corrupt_unconfirmed", False):
            raise HTTPException(status_code=503, detail="Session read failed; background integrity check pending.") from exc
        # A damaged store is unavailable, not empty and not an internal error (#72046).
        db_path = _session_db_path_for_profile(profile)
        if not (note_storage_error(db_path, exc) or is_malformed_db_error(exc)):
            _log.exception("GET /api/sessions failed")
            raise HTTPException(status_code=500, detail="Internal server error") from exc
        _log.error("GET /api/sessions: state.db at %s is corrupt: %s", db_path, exc)
        raise HTTPException(status_code=503, detail=dict(CORRUPT_STORE_DETAIL)) from exc
    except StateDbReplacedError:
        # RuntimeError family, not sqlite3: same 503 payload as the analytics reads (#110054).
        with corrupt_store_as_status(_session_db_path_for_profile(profile)):
            raise
    except Exception:  # health: allow BLE001 -- the route's 500 boundary (moved from get_sessions); logs the traceback
        _log.exception("GET /api/sessions failed")
        raise HTTPException(status_code=500, detail="Internal server error")


def _is_compression_edge(child: dict, parent: dict) -> bool:
    parent_ended_at = parent.get("ended_at")
    started_at = child.get("started_at")
    return (
        parent.get("end_reason") == "compression"
        and parent_ended_at is not None
        and started_at is not None
        and started_at >= parent_ended_at)


@search_router.get("/api/sessions/search")
async def search_sessions(
    q: str = "", limit: int = 20, profile: Optional[str] = None, source: str | None = None,
    sources: str | None = None, exclude_sources: str | None = None):
    """Search sessions by ID (first), title, then FTS5 message content.

    Results are deduped by compression lineage, not raw ``session_id``:
    auto-compression rotates a chat onto a fresh id and leaves the old segment
    in the FTS index.  Branches also use ``parent_session_id`` but are real
    alternate conversations — they are NOT collapsed into the parent.
    """
    if not q or not q.strip():
        return {"results": []}
    from hermes_cli import aurora_sessions
    if aurora_sessions.is_aurora_sessions_enabled():
        try:
            row_profile = _serving_profile(profile)
            safe_limit = max(1, min(int(limit or 20), 100))
            results = await asyncio.to_thread(
                aurora_sessions.search_sessions,
                q,
                profile_name=row_profile,
                source=source or None,
                sources=_csv(sources) or None,
                exclude_sources=_csv(exclude_sources) or None,
                limit=safe_limit,
            )
            return {"results": results}
        except aurora_sessions.AuroraSessionsError as exc:
            _log.warning("GET /api/sessions/search Aurora read failed, falling back to SQLite: %s", exc)
    with http_failure("GET /api/sessions/search failed", 500, detail="Search failed"):
        row_profile = _serving_profile(profile)

        def _search(db):
            safe_limit = max(1, min(int(limit or 20), 100))
            source_filter = source or None
            source_list = _csv(sources)
            include_sources = [source_filter] if source_filter else (source_list or None)
            exclude_list = _csv(exclude_sources)
            now = time.time()

            def get_session(sid):
                try:
                    return db.get_session(sid)
                except Exception:
                    return None

            # Walk parent_session_id to the compression root, memoized per
            # chain; stops at branch/delegate edges (those stay searchable).
            root_cache: dict = {}

            def compression_root(session_id: str) -> str:
                chain, cur, root = [], session_id, session_id
                while cur and cur not in chain:  # ``not in chain`` guards parent cycles
                    if cur in root_cache:
                        root = root_cache[cur]
                        break
                    chain.append(cur)
                    s = get_session(cur)
                    parent = s.get("parent_session_id") if isinstance(s, dict) else None
                    parent_session = get_session(parent) if parent else None
                    if not parent_session or not _is_compression_edge(s, parent_session):
                        root = cur
                        break
                    cur = parent
                for node in chain:
                    root_cache[node] = root
                return root

            tip_cache: dict = {}

            def lineage_tip(session_id: str) -> str:
                # Resolve the tip from the MATCHED id, never from the lineage
                # root: the forward chain walk is defensively bounded, so a
                # lineage deeper than the bound truncates to a stale mid id
                # when started at the root. Resuming from the matched id is
                # what the CLI does and always reaches the live tip (#125041).
                if session_id not in tip_cache:
                    try:
                        tip_cache[session_id] = db.get_compression_tip(session_id) or session_id
                    except Exception:
                        tip_cache[session_id] = session_id
                return tip_cache[session_id]

            # One keyspace for id-hits and content-hits, keyed by lineage root;
            # first hit wins, and ID matches run first.
            seen: dict = {}

            def add_lineage_result(raw_sid: str, payload: dict) -> None:
                if not raw_sid:
                    return
                root = compression_root(raw_sid)
                if root in seen or len(seen) >= safe_limit:
                    return
                payload = dict(payload)
                sid = lineage_tip(raw_sid)
                payload["session_id"] = sid
                payload["lineage_root"] = root
                payload["profile"] = row_profile
                payload["is_default_profile"] = row_profile == "default"
                try:
                    row = db.get_session_rich_row(sid)
                except Exception:
                    row = None
                if row:
                    last_active = row.get("last_active") or row.get("started_at")
                    payload.update({
                        "id": row.get("id") or sid,
                        "source": row.get("source"),
                        "model": row.get("model"),
                        "title": row.get("title"),
                        "started_at": row.get("started_at"),
                        "ended_at": row.get("ended_at"),
                        "last_active": last_active,
                        "is_active": (
                            row.get("ended_at") is None and (now - (last_active or 0)) < 300),
                        "message_count": row.get("message_count") or 0,
                        "tool_call_count": row.get("tool_call_count") or 0,
                        "input_tokens": row.get("input_tokens") or 0,
                        "output_tokens": row.get("output_tokens") or 0,
                        "preview": row.get("preview"),
                        "parent_session_id": row.get("parent_session_id"),
                        "profile": _serving_profile(profile),
                        "archived": bool(row.get("archived"))})
                else:
                    payload["id"] = sid
                seen[root] = payload

            def hit_payload(row: dict, snippet: str, role, session_started) -> dict:
                # `last_active` rides only on id-match rows (sessions table); FTS
                # hits have no row recency and leave it null so the desktop can
                # fall back to session_started instead of inventing one.
                return {
                    "snippet": snippet, "role": role, "source": row.get("source"),
                    "model": row.get("model"), "session_started": session_started,
                    "last_active": row.get("last_active")}

            # Direct ID matches first (pasted ids never appear in message text).
            for row in db.search_sessions_by_id(
                q, limit=safe_limit, include_archived=True, source=source_filter,
                sources=source_list or None, exclude_sources=exclude_list or None):
                sid = row.get("id")
                preview = (row.get("preview") or "").strip()
                snippet = preview or f"Session ID: {sid}"
                add_lineage_result(sid, hit_payload(row, snippet, None, row.get("started_at")))

            # Title matches precede content hits (#66242): the FTS index
            # only covers message content, so a term that lives solely in a
            # manually-set sessions.title would otherwise return nothing. The
            # DB layer already knows how to LIKE-match titles across the whole
            # compression chain (list_sessions_rich(search_query=) — the same
            # helper the sidebar listing uses), so reuse it rather than adding
            # a second title query path here. Best-effort: an old/odd store
            # that rejects the call just skips the lane.
            if len(seen) < safe_limit:
                try:
                    title_rows = db.list_sessions_rich(
                        search_query=q.strip(), include_archived=True, order_by_last_active=True,
                        source=source_filter, sources=source_list or None,
                        exclude_sources=exclude_list or None, limit=safe_limit)
                except Exception:  # health: allow BLE001 -- best-effort supplement lane: an old/odd store that rejects the search_query read must not fail the id+content results already collected
                    _log.debug("Title-match supplement skipped for %r", q[: 200])
                    title_rows = []
                for row in title_rows:
                    if len(seen) >= safe_limit:
                        break
                    sid = row.get("id")
                    if not sid:
                        continue
                    preview = (row.get("preview") or "").strip()
                    add_lineage_result(
                        sid, hit_payload(row, preview or f"Session title matched: {q.strip()}",
                                         None, row.get("started_at")))
            # Prefix wildcards so partial words match ("nimb" -> "nimb*");
            # quoted phrases and existing wildcards are kept as-is.
            prefix_query = " ".join(
                tok if tok.startswith('"') or tok.endswith("*") else tok + "*"
                for tok in re.findall(r'"[^"]*"|\S+', q.strip()))
            # Over-fetch so lineage dedup can still surface `limit` distinct
            # conversations when several hits collapse onto one root.
            matches = db.search_messages(
                query=prefix_query, source_filter=include_sources,
                exclude_sources=exclude_list or None, limit=max(safe_limit * 5, 50),
                fields=("session_id", "role", "snippet", "source", "model", "session_started"))
            for m in matches:
                if len(seen) >= safe_limit:
                    break
                add_lineage_result(
                    m["session_id"],
                    hit_payload(m, m.get("snippet", ""), m.get("role"), m.get("session_started")))

            return {"results": list(seen.values())}

        # FTS over a large state.db is the slowest read here; keep it off the loop (#60747).
        return await asyncio.to_thread(_with_db, profile, _search, read_only=True)


@manage_router.post("/api/sessions/bulk-delete")
async def bulk_delete_sessions_endpoint(body: BulkDeleteSessions):
    """Delete every session in ``body.ids`` in one transaction (POST: many
    clients refuse a DELETE body).

    Per :meth:`SessionDB.delete_sessions`: unknown ids are skipped (``deleted``
    reports what really happened), children are orphaned, active/archived rows
    ARE deleted (hand-picked), on-disk cleanup is left to the next prune.

    Compression chains are deleted whole: the sessions list shows one row per
    logical conversation carrying the chain *tip's* id, so deleting only that
    row would leave the root to resurface as the previous chain link on the
    next reload (#57543). ``deleted`` still counts the selected rows, not the
    expanded chain links.
    """
    # Hard cap so a runaway selection can't lock the writer for long.
    if len(body.ids) > 500:
        raise HTTPException(status_code=400, detail="ids must contain at most 500 entries")
    profile = destructive_profile(body.profile, "POST /api/sessions/bulk-delete")
    skipped: list[str] = []  # rows a live turn/compression still owns; the UI must keep them listed
    deleted = await asyncio.to_thread(_with_db, profile, lambda db: db.delete_sessions(
        body.ids, exclude_active_write_guards=True, skipped_ids=skipped,
        include_compression_chain=True), read_only=False)
    return {"ok": True, "deleted": deleted, "skipped_active": skipped}


@manage_router.post("/api/sessions/import")
async def import_sessions_endpoint(request: Request):
    """Import sessions exported from the dashboard or CLI (session rows only —
    ``/api/ops/import`` restores a whole backup archive)."""
    try:
        raw_body = await _read_session_import_body(request)
        body = SessionImport.model_validate_json(raw_body)
    except HTTPException:
        raise
    except ValueError as exc:
        raise HTTPException(status_code=400, detail="Invalid session import payload") from exc

    from hermes_cli.web_server_sessions import _mutate_session_request
    anchor = body.sessions[0].get('id', '') if body.sessions else ''
    return await _mutate_session_request(request, body.profile, anchor,
        request_id=body.request_id, expected_revision=body.expected_revision,
        operation='import', payload={'sessions': body.sessions})


@manage_router.get("/api/sessions/empty/count")
async def count_empty_sessions_endpoint(profile: Optional[str] = None):
    """Count of empty, ended, non-archived sessions (the "Delete empty (N)" button)."""
    from hermes_cli import aurora_sessions

    if aurora_sessions.is_aurora_sessions_enabled():
        try:
            prof = _serving_profile(profile)
            count = await asyncio.to_thread(aurora_sessions.count_empty_sessions, profile_name=prof)
            return {"count": count}
        except aurora_sessions.AuroraSessionsError as exc:
            if aurora_sessions.is_aurora_primary_enabled():
                raise HTTPException(status_code=503, detail=str(exc)) from exc
            _log.warning("GET /api/sessions/empty/count Aurora failed, falling back to SQLite: %s", exc)
    count = await asyncio.to_thread(
        _with_db, profile, lambda db: db.count_empty_sessions(), read_only=True)
    return {"count": count}


@manage_router.delete("/api/sessions/empty")
async def delete_empty_sessions_endpoint(profile: Optional[str] = None):
    """Delete every empty, ended, non-archived session in one transaction.

    "Empty" means NO ``messages`` rows at all — a rewound/compacted chat reads
    ``message_count == 0`` while its soft-archived rows are the only transcript
    copy (see :meth:`SessionDB.delete_empty_sessions`).

    * Active sessions are skipped (``ended_at IS NULL``) so a live agent isn't yanked mid-handshake. *
    Archived sessions are skipped — the user explicitly chose to keep those rows. * Children of deleted
    parents are orphaned, not cascade-deleted. See #95868.
    """
    profile = destructive_profile(profile, "DELETE /api/sessions/empty")
    from hermes_cli import aurora_sessions

    if aurora_sessions.is_aurora_primary_enabled():
        deleted = await asyncio.to_thread(aurora_sessions.delete_empty_sessions, profile_name=_serving_profile(profile))
        return {"ok": True, "deleted": deleted}
    deleted = await asyncio.to_thread(
        _with_db, profile,
        lambda db: db.delete_empty_sessions(sessions_dir=_session_files_dir(profile)), read_only=False)
    return {"ok": True, "deleted": deleted}


@manage_router.get("/api/sessions/stats")
async def get_session_stats(profile: Optional[str] = None):
    """Session-store statistics (mirrors `hermes sessions stats`)."""
    from hermes_cli import aurora_sessions

    if aurora_sessions.is_aurora_sessions_enabled():
        try:
            prof = _serving_profile(profile)
            return await asyncio.to_thread(aurora_sessions.get_session_stats, profile_name=prof)
        except aurora_sessions.AuroraSessionsError as exc:
            if aurora_sessions.is_aurora_primary_enabled():
                raise HTTPException(status_code=503, detail=str(exc)) from exc
            _log.warning("GET /api/sessions/stats Aurora failed, falling back to SQLite: %s", exc)
    def _stats(db):
        out = {
            # exclude_children=True: the dashboard Sessions page pairs these counts with
            # list_sessions_rich rows, which collapse compression chains to one row carrying
            # the tip's id — the raw row count is inflated by the hidden chain links (#54298).
            "total": db.session_count(include_archived=True, exclude_children=True),
            "active_store": db.session_count(include_archived=False, exclude_children=True),
            "archived": db.session_count(archived_only=True, exclude_children=True), "messages": db.message_count(),
            "by_source": {}}
        try:
            out["by_source"] = db.session_count_by_source(
                include_archived=True, exclude_children=True)
        except Exception:
            pass
        return out

    return await asyncio.to_thread(_with_db, profile, _stats, read_only=True)


def _session_detail_read(session_id: str, profile: Optional[str] = None):
    from hermes_cli import aurora_sessions

    if aurora_sessions.is_aurora_sessions_enabled():
        try:
            target_profile = _cron_profile_home(profile)[0] if profile else None
            session = aurora_sessions.get_session(session_id, profile_name=target_profile)
        except aurora_sessions.AuroraSessionsError as exc:
            _log.warning("GET /api/sessions/%s Aurora read failed, falling back to SQLite: %s", session_id, exc)
        else:
            if session is None:
                raise HTTPException(status_code=404, detail=_NOT_FOUND)
            row_profile = target_profile or session.get("profile") or _serving_profile(profile)
            session["profile"] = row_profile
            session["is_default_profile"] = row_profile == "default"
            annotate_kanban_activity([session], display=True)
            from hermes_cli.web_routers.cron import cron_run_scheduler_owned

            owned = cron_run_scheduler_owned(session, profile)
            if owned is not None:
                session["scheduler_owned"] = owned
            return session

    def _detail(db):
        sid = _resolve_session_id(db, session_id)
        session = db.get_session(sid) if sid else None
        if not session:
            raise HTTPException(status_code=404, detail=_NOT_FOUND)
        # Always stamp the owner: unowned default-profile rows made multi-profile
        # clients resolve them to whichever gateway happened to be active.
        session["profile"] = _serving_profile(profile)
        session["is_default_profile"] = session["profile"] == "default"
        # Older/open sidebar rows can be restored from detail rather than a
        # recency page. They need the same display annotation as list rows over
        # the same lineage, not a strict global re-read on every poll. [daveey]
        session["_lineage_ids"] = db.get_compression_chain(sid)
        annotate_kanban_activity([session], display=True)
        # A cron run's liveness is scheduler ownership, not the 300s activity
        # window (#88443): a run inside a long tool call is still owned. A
        # unified-runtime run's local id names no job, so stamp its identity first.
        from hermes_cli.web_routers.cron import cron_run_scheduler_owned

        if session.get("source") == "cron":
            session.update(db.cron_run_identity(sid) or {})
        owned = cron_run_scheduler_owned(session, profile)
        if owned is not None:
            session["scheduler_owned"] = owned
        return session

    return _with_db(profile, _detail, read_only=True)


# Identical in-flight session_id+profile polls share one AnyIO worker. Distinct ids still
# enter the pool; the cap is only so a burst of different chats is not serialized. [daveey]
_session_detail_admitted = coalesced_read(
    _session_detail_read, admission_key=lambda args: (args["session_id"], args["profile"]),
    max_concurrent=32)


@manage_router.get("/api/sessions/{session_id}")
async def get_session_detail(session_id: str, profile: Optional[str] = None):
    return await _session_detail_admitted(session_id, profile)


@manage_router.get("/api/sessions/{session_id}/mutation-snapshot")
async def get_session_mutation_snapshot(session_id: str, request: Request, profile: Optional[str] = None):
    from hermes_cli import aurora_sessions

    if aurora_sessions.is_aurora_primary_enabled():
        prof = _cron_profile_home(profile)[0] if profile else None
        row = await asyncio.to_thread(aurora_sessions.get_session, session_id, profile_name=prof)
        return {'session_id': session_id, 'exists': row is not None,
                'runtime_revision': int(row.get('runtime_revision') or 0) if row else 0,
                'runtime_generation': int(row.get('runtime_generation') or 0) if row else None}
    from hermes_cli.web_server_sessions import _session_mutation_context
    authority, _actor = _session_mutation_context(request, profile)
    if authority is None:  # standalone serve: the counters the offline receipt checks
        row = await asyncio.to_thread(_with_db, profile, lambda db: db.get_session(session_id), read_only=True)
    else:
        row = authority.db.get_session(session_id)
    # An absent import anchor has revision zero by the owner's storage contract,
    # not by a client guessing after a failed or stale detail request.
    return {'session_id': session_id, 'exists': row is not None,
            'runtime_revision': row['runtime_revision'] if row else 0,
            'runtime_generation': row['runtime_generation'] if row else None}


@manage_router.get("/api/sessions/{session_id}/latest-descendant")
async def get_session_latest_descendant(session_id: str, profile: Optional[str] = None):
    from hermes_cli import aurora_sessions

    if aurora_sessions.is_aurora_sessions_enabled():
        try:
            prof = _cron_profile_home(profile)[0] if profile else None
            res = await asyncio.to_thread(aurora_sessions.get_latest_descendant, session_id, profile_name=prof)
        except aurora_sessions.AuroraSessionsError as exc:
            if aurora_sessions.is_aurora_primary_enabled():
                raise HTTPException(status_code=503, detail=str(exc)) from exc
            _log.warning("GET /api/sessions/%s/latest-descendant Aurora failed, falling back to SQLite: %s", session_id, exc)
        else:
            if res is None:
                raise HTTPException(status_code=404, detail=_NOT_FOUND)
            return res
    latest, path = await asyncio.to_thread(
        _with_db, profile, lambda db: _session_latest_descendant(session_id, db), read_only=True)
    if not latest:
        raise HTTPException(status_code=404, detail=_NOT_FOUND)
    return {
        "requested_session_id": path[0] if path else session_id, "session_id": latest, "path": path,
        "changed": bool(path and latest != path[0])}


def _stored_tool_call_labels(message: dict) -> dict:
    from agent.display import tool_labels_for_call
    from tools.tool_labels import BRIDGE_TOOL_NAMES

    out = {}
    for call in message.get("tool_calls") or ():
        if not isinstance(call, dict):
            continue
        fn = call.get("function") if isinstance(call.get("function"), dict) else {}
        call_id, name = str(call.get("id") or ""), str(fn.get("name") or "")
        if not call_id or name not in BRIDGE_TOOL_NAMES:
            continue
        try:
            args = json.loads(fn.get("arguments") or "{}")
        except (TypeError, ValueError):
            args = {}
        labels = [label.as_payload() for label in tool_labels_for_call(name, args if isinstance(args, dict) else {})]
        if labels:
            out[call_id] = labels
    return out


def _with_tool_call_labels(message: dict) -> dict:
    labels = _stored_tool_call_labels(message)
    return {**message, "tool_call_labels": labels} if labels else message


def _history_profile_home(profile):
    if profile:
        return _cron_profile_home(profile)[1]
    # An omitted profile reads this process's DB (including custom HERMES_HOME),
    # not necessarily the registered default profile used by cron routes.
    from hermes_cli.config import get_hermes_home

    return get_hermes_home()


def _session_files_dir(profile) -> Path:
    """Transcript dir of the profile whose store a delete targets: ``SessionDB.delete_session`` only
    unlinks the session's on-disk artifacts when handed this, and a row-only delete leaves the
    (secret-bearing) ``session_<id>.json`` snapshots and ``request_dump_<id>_*.json`` readable after
    the user removed the session (#55088, #60207)."""
    return _history_profile_home(profile) / "sessions"


def _is_untyped_scaffold_notice(message) -> bool:
    """A ``[System: …]`` role=user row persisted without a ``display_kind``.

    ``[System:`` is a reserved gateway-notice namespace — it must never render as a user
    bubble (the gateway's own history projection drops these rows outright) — but recovery
    scaffolding written before typing existed carries no kind. Rows WITH a kind
    (``model_switch``, …) are timeline entries and keep flowing.
    """
    if not isinstance(message, dict) or message.get("role") != "user" or message.get("display_kind"):
        return False
    content = message.get("content")
    return isinstance(content, str) and content.lstrip().startswith("[System:")


def _project_for_display(messages: list, *, home=None, inline_images: bool = True) -> list:
    """Replace compaction summaries with their display-only projection and hide untyped
    gateway-scaffold notices.

    Recovery scaffolding (e.g. the stream-timeout nudge appended when a tool call's stream
    is cut) persists as a ``[System: …]`` ``role=user`` row with no ``display_kind``. This
    projection feeds the Desktop's transcript prefetch, which addresses VISIBLE user rows by
    durable row id — and the gateway truncation resolver refuses scaffold rows fail-closed,
    so a shipped scaffold row can never resolve as a rewind/regenerate target and dead-ends
    every retry (``refusing truncation without fallback``). Hide them the same way the
    Desktop collapses other display-only rows; typed notices stay for the timeline.
    """
    from agent.compaction_display import project_compaction_message_for_display
    from agent.context_compressor import is_compaction_summary_message
    from agent.conversation_compression import _extract_steer_text_from_message
    from agent.history_commentary import project_history_commentary
    from agent.message_metadata import withheld_prompt_text
    from agent.prompt_builder import STEER_DISPLAY_KIND
    from agent.turn_failure_copy import CONTENT_REFUSED_DISPLAY_KIND, untyped_failed_turn_display_kind

    # inline_images=False (#116511): render content through the gateway's ``_coerce_message_text``
    # projection so a data-URI image part becomes ``[image]`` — the same branch session.resume's
    # ``inline_images=false`` uses, kilobytes instead of re-transmitting every stored attachment.
    coerce = None
    if not inline_images:
        from tui_gateway.session_history import _coerce_message_text

        def coerce(message: dict) -> dict:
            if message.get("content") is not None:
                return {**message, "content": _coerce_message_text(message["content"], image_urls=False)}
            return message

    projected_messages = []
    for message in messages:
        message = _with_tool_call_labels(message)
        if coerce is not None:
            message = coerce(message)
        # Same read-side typing as session.resume (tui_gateway/session_history.py).
        failed_turn = not message.get("display_kind") and untyped_failed_turn_display_kind(
            message.get("role"), message.get("content"))
        if failed_turn:
            message = {**message, "display_kind": failed_turn}
        if _is_untyped_scaffold_notice(message):
            projected = message.copy()
            projected["display_kind"] = "hidden"
            projected_messages.append(projected)
            continue
        # Mid-turn steer: the user's own words, not the model-facing marker (same as session.resume).
        if message.get("role") == "user" and message.get("display_kind") == STEER_DISPLAY_KIND and (
                steer_text := _extract_steer_text_from_message(message)):
            message = {**message, "display_content": steer_text}
        # A pre_llm_call veto stores a placeholder; the transcript shows what the user typed.
        if message.get("role") == "user" and (typed := withheld_prompt_text(message)) is not None:
            message = {**message, "display_content": typed}
        if not is_compaction_summary_message(message):
            projected_messages.append(message)
            continue
        display_view = project_compaction_message_for_display(message)
        projected = message.copy()
        if display_view is None:
            if not projected.get("display_kind"):
                projected["display_kind"] = "hidden"
        else:
            # Keep the physical content for inspection/export compatibility;
            # Desktop consumes this display-only projection. A legacy hidden
            # wrapper must not hide a successfully recovered live ask.
            projected["display_content"] = display_view.get("content")
            # A refused ask embedded in a carrier keeps its content_refused tag so the reopened
            # transcript still renders the greyed refused block (#149708 review).
            if projected.get("display_kind") != CONTENT_REFUSED_DISPLAY_KIND:
                projected.pop("display_kind", None)
        projected_messages.append(projected)
    return project_history_commentary(projected_messages, home=home)


# [daveey] The Desktop marks its transcript reads (electron/display-transcript.ts). Those pages drop provider
# replay data the transcript never shows and are gzipped: a long hub session's 120-row page went from 1.4 MB to
# 168 KB, which over the SSH tunnel is the difference between a 2.5 s and a sub-second open. Other clients
# (no header) get the full page as before.
DISPLAY_TRANSCRIPT_HEADER = "x-hermes-display-transcript"


def _slim_for_display(messages):
    """Drop what a transcript view never reads: ``reasoning_details`` when ``reasoning`` carries the text, and
    ``reasoning_content`` when it repeats ``reasoning``. Messages without ``reasoning`` keep both (the Desktop
    falls back to them for display)."""
    out = []
    for m in messages:
        if isinstance(m, dict) and m.get("reasoning") and (
                "reasoning_details" in m or m.get("reasoning_content") == m.get("reasoning")):
            m = dict(m)
            m.pop("reasoning_details", None)
            if m.get("reasoning_content") == m.get("reasoning"):
                m.pop("reasoning_content", None)
        out.append(m)
    return out


def _display_transcript_response(request: Request, body: dict):
    import gzip as _gzip

    from fastapi.responses import Response

    if "gzip" not in (request.headers.get("accept-encoding") or "").lower():
        return body
    raw = json.dumps(jsonable_encoder(body), ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    return Response(content=_gzip.compress(raw, compresslevel=5), media_type="application/json",
                    headers={"Content-Encoding": "gzip", "Vary": "Accept-Encoding"})


@manage_router.get("/api/sessions/{session_id}/messages")
async def get_session_messages(
    request: Request,
    session_id: str, profile: Optional[str] = None, limit: Optional[int] = Query(None, ge=0),
    offset: int = Query(0, ge=0), order: Optional[str] = Query(None),
    include_compacted: bool = Query(False), inline_images: bool = Query(True),
    after_id: Optional[int] = Query(None, ge=0)):
    if order not in (None, "oldest", "latest"):
        raise HTTPException(status_code=400, detail="order must be one of: oldest, latest")
    # A direct call (not through FastAPI) leaves the Query() defaults in place: only a real int is a delta ask.
    if isinstance(after_id, int) and not isinstance(after_id, bool):
        return await _session_messages_after(request, session_id, profile, after_id,
                                             limit if isinstance(limit, int) else None, inline_images)

    from hermes_cli import aurora_sessions

    if aurora_sessions.is_aurora_sessions_enabled():
        default_page = limit is None
        latest_page = order == "latest" or (order is None and default_page)
        _limit = 500 if default_page else min(limit, 500)
        try:
            target_profile = _cron_profile_home(profile)[0] if profile else None
            aurora_res = await asyncio.to_thread(
                aurora_sessions.get_messages,
                session_id,
                profile_name=target_profile,
                limit=_limit,
                offset=offset,
                order="latest" if latest_page else "oldest",
                channel="all",
                include_ancestors=True,
                include_compacted=include_compacted if isinstance(include_compacted, bool) else False,
            )
        except aurora_sessions.AuroraSessionsError as exc:
            _log.warning("GET /api/sessions/%s/messages Aurora read failed, falling back to SQLite: %s", session_id, exc)
        else:
            if aurora_res is None:
                raise HTTPException(status_code=404, detail=_NOT_FOUND)
            sid = aurora_res["session_id"]
            messages = aurora_res["messages"]
            projected_messages = await asyncio.to_thread(
                _project_for_display, messages, home=_history_profile_home(profile),
                inline_images=inline_images)
            display = request.headers.get(DISPLAY_TRANSCRIPT_HEADER) == "1"
            if display:
                projected_messages = _slim_for_display(projected_messages)
            body = {
                "session_id": sid,
                "profile": _serving_profile(profile),
                "messages": projected_messages,
                "pagination": {
                    "limit": _limit, "offset": offset,
                    "order": order or ("latest" if limit is None else "oldest"),
                    "returned": len(projected_messages)}}
            return _display_transcript_response(request, body) if display else body

    def _read(db):
        sid = _resolve_session_id(db, session_id)
        if not sid:
            return None
        sid = db.resolve_resume_session_id(sid)
        # Always page (an omitted limit used to load whole transcripts). Explicit
        # pagination anchors at the start; the default view is the latest page.
        default_page = limit is None
        latest_page = order == "latest" or (order is None and default_page)
        _limit = 500 if default_page else min(limit, 500)
        # Include compression-ancestor messages so the REST transcript
        # matches the gateway's session.resume (which uses
        # include_ancestors=True). Without this, the desktop's REST
        # prefetch only shows the child continuation's messages after a
        # compression rotation, hiding the pre-compaction transcript
        # (#51058).
        return sid, _limit, db.get_messages(
            sid, limit=_limit, offset=offset, latest=latest_page,
            include_compacted=include_compacted, include_ancestors=True)

    result = await asyncio.to_thread(_with_db, profile, _read, read_only=True)
    if result is None:
        raise HTTPException(status_code=404, detail=_NOT_FOUND)
    sid, _limit, messages = result
    projected_messages = await asyncio.to_thread(
        _project_for_display, messages, home=_history_profile_home(profile),
        inline_images=inline_images)
    display = request.headers.get(DISPLAY_TRANSCRIPT_HEADER) == "1"
    if display:
        projected_messages = _slim_for_display(projected_messages)
    body = {
        "session_id": sid,
        # The same stamp list rows carry, so the Desktop keys a page under the
        # owner it already routes the session by.
        "profile": _serving_profile(profile),
        "messages": projected_messages,
        "pagination": {
            "limit": _limit, "offset": offset,
            "order": order or ("latest" if limit is None else "oldest"),
            "returned": len(projected_messages)}}
    return _display_transcript_response(request, body) if display else body


@manage_router.get("/api/sessions/{session_id}/events")
async def get_session_events_route(
    session_id: str,
    profile: Optional[str] = None,
    event_kind: Optional[str] = Query(None),
    after_id: int = Query(0, ge=0),
    limit: int = Query(200, ge=1, le=1000),
    include_ancestors: bool = Query(True),
):
    _event_kind = event_kind if isinstance(event_kind, str) else None
    _after_id = after_id if isinstance(after_id, int) and not isinstance(after_id, bool) else 0
    _limit = limit if isinstance(limit, int) and not isinstance(limit, bool) else 200
    _include_ancestors = include_ancestors if isinstance(include_ancestors, bool) else True

    from hermes_cli import aurora_sessions

    if aurora_sessions.is_aurora_sessions_enabled():
        try:
            prof = _cron_profile_home(profile)[0] if profile else None
            res = await asyncio.to_thread(
                aurora_sessions.get_session_events,
                session_id,
                event_kind=_event_kind,
                after_id=_after_id,
                limit=_limit,
                include_ancestors=_include_ancestors,
                profile_name=prof,
            )
        except aurora_sessions.AuroraSessionsError as exc:
            if aurora_sessions.is_aurora_primary_enabled():
                raise HTTPException(status_code=503, detail=str(exc)) from exc
            _log.warning("GET /api/sessions/%s/events Aurora failed, falling back to SQLite: %s", session_id, exc)
        else:
            if res is None:
                raise HTTPException(status_code=404, detail=_NOT_FOUND)
            return {"session_id": res["session_id"], "profile": _serving_profile(profile), "events": res["events"]}

    def _read(db):
        sid = _resolve_session_id(db, session_id)
        if not sid:
            return None
        sid = db.resolve_resume_session_id(sid)
        if not hasattr(db, "get_session_events"):
            return sid, []
        return sid, db.get_session_events(
            sid,
            event_kind=_event_kind,
            after_id=_after_id,
            limit=_limit,
            include_ancestors=_include_ancestors,
        )

    result = await asyncio.to_thread(_with_db, profile, _read, read_only=True)
    if result is None:
        raise HTTPException(status_code=404, detail=_NOT_FOUND)
    sid, events = result
    return {
        "session_id": sid,
        "profile": _serving_profile(profile),
        "events": events,
    }


# [daveey] Push-driven transcript deltas (``sessions.moved``): one page after a cached tail's last row.
SESSION_MESSAGES_AFTER_DEFAULT_LIMIT = 200


async def _session_messages_after(request: Request, session_id: str, profile: Optional[str], after_id: int,
                                  limit: Optional[int], inline_images: bool):
    """``GET /api/sessions/{id}/messages?after_id=N``: the live display rows of the stored session that holds
    the messages (the same ``resolve_resume_session_id`` redirect the latest page uses) after row ``N``.

    ``delta.anchor_found`` False (row N is not a live row of that session: rewind, compaction, rotation) and
    ``delta.has_more`` True (more than ``limit`` rows: a gap) both tell the Desktop its cached run cannot be
    extended cleanly; it refetches the latest page instead. ``session_id`` names the session read, so a caller
    whose key resolved elsewhere (a compression rotation) refetches too. ``delta.transcript_revision`` moves on
    an in-place rewrite of an older row. Bounded like every page: at most 500 rows."""
    _limit = SESSION_MESSAGES_AFTER_DEFAULT_LIMIT if limit is None else min(limit, 500)

    from hermes_cli import aurora_sessions

    if aurora_sessions.is_aurora_sessions_enabled():
        try:
            target_profile = _cron_profile_home(profile)[0] if profile else None
            aurora_res = await asyncio.to_thread(
                aurora_sessions.get_messages,
                session_id,
                profile_name=target_profile,
                limit=_limit,
                after_id=after_id,
                channel="all",
                include_ancestors=True,
            )
        except aurora_sessions.AuroraSessionsError as exc:
            _log.warning("GET /api/sessions/%s/messages?after_id Aurora read failed, falling back to SQLite: %s", session_id, exc)
        else:
            if aurora_res is None:
                raise HTTPException(status_code=404, detail=_NOT_FOUND)
            sid = aurora_res["session_id"]
            rows = aurora_res["messages"]
            projected = await asyncio.to_thread(
                _project_for_display, rows[:_limit], home=_history_profile_home(profile), inline_images=inline_images)
            if request.headers.get(DISPLAY_TRANSCRIPT_HEADER) == "1":
                projected = _slim_for_display(projected)
            body = {
                "session_id": sid,
                "profile": _serving_profile(profile),
                "messages": projected,
                "delta": {"after_id": after_id, "anchor_found": bool(aurora_res.get("anchor_found", True)),
                          "fold_conflict": False, "has_more": bool(aurora_res.get("has_more", False)),
                          "transcript_revision": 0, "limit": _limit,
                          "returned": len(projected)}}
            return _delta_response(request, body)

    def _read(db):
        sid = _resolve_session_id(db, session_id)
        if not sid:
            return None
        sid = db.resolve_resume_session_id(sid)
        return sid, db.get_display_messages_after(sid, after_id, _limit + 1)

    result = await asyncio.to_thread(_with_db, profile, _read, read_only=True)
    if result is None:
        raise HTTPException(status_code=404, detail=_NOT_FOUND)
    sid, page = result
    rows = page["messages"]
    has_more = len(rows) > _limit
    projected = await asyncio.to_thread(
        _project_for_display, rows[:_limit], home=_history_profile_home(profile), inline_images=inline_images)
    if request.headers.get(DISPLAY_TRANSCRIPT_HEADER) == "1":
        projected = _slim_for_display(projected)
    body = {
        "session_id": sid,
        "profile": _serving_profile(profile),
        "messages": projected,
        "delta": {"after_id": after_id, "anchor_found": bool(page["anchor_found"]),
                  "fold_conflict": bool(page.get("fold_conflict")), "has_more": has_more,
                  "transcript_revision": page["transcript_revision"], "limit": _limit,
                  "returned": len(projected)}}
    return _delta_response(request, body)


# A delta this small is cheaper sent as is than gzipped (most pushes carry a row or two).
DELTA_GZIP_MIN_BYTES = 16 * 1024


def _delta_response(request: Request, body: dict):
    """The latest page's gzip path (``_display_transcript_response``) for a delta big enough to gain from it."""
    if "gzip" not in (request.headers.get("accept-encoding") or "").lower():
        return body
    raw = json.dumps(jsonable_encoder(body), ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    if len(raw) < DELTA_GZIP_MIN_BYTES:
        from fastapi.responses import Response
        return Response(content=raw, media_type="application/json")
    return _display_transcript_response(request, body)


def _timeline_session_id(db, session_id: str, owner: str) -> str:
    # Durable jump addresses are exact ids, never title/prefix guesses. A NULL
    # legacy owner belongs to this profile's store, just like /messages pages.
    def owned(sid):
        if getattr(db, "_aurora_primary", False):
            row = db.get_session(sid)
            return row is not None and row.get("profile_name") in (None, owner)
        row = db._read_one("SELECT profile_name FROM sessions WHERE id = ?", (sid,))
        return row is not None and row["profile_name"] in (None, owner)

    if not owned(session_id):
        raise HTTPException(status_code=404, detail=_NOT_FOUND)
    sid = db.resolve_resume_session_id(session_id)
    if not owned(sid):
        raise HTTPException(status_code=404, detail=_NOT_FOUND)
    return sid


@manage_router.get("/api/sessions/{session_id}/timeline")
async def get_session_timeline(
    session_id: str, profile: Optional[str] = None,
    limit: int = Query(500, ge=1, le=500), after_row_id: int = Query(0, ge=0),
):
    """Prompt metadata only, including compacted display history (never rewind rows).

    ``next_cursor`` is a stable logical first-row id; pass it as ``after_row_id``.
    Entry ``row_id`` addresses the current representative for /messages/around.
    """
    from hermes_state_timeline import get_session_timeline as read_timeline
    from hermes_cli import aurora_sessions

    owner = _serving_profile(profile)
    if aurora_sessions.is_aurora_sessions_enabled():
        try:
            prof = _cron_profile_home(profile)[0] if profile else None
            res = await asyncio.to_thread(
                aurora_sessions.get_session_timeline,
                session_id,
                limit=limit,
                after_row_id=after_row_id,
                profile_name=prof,
            )
        except aurora_sessions.AuroraSessionsError as exc:
            if aurora_sessions.is_aurora_primary_enabled():
                raise HTTPException(status_code=503, detail=str(exc)) from exc
            _log.warning("GET /api/sessions/%s/timeline Aurora failed, falling back to SQLite: %s", session_id, exc)
        else:
            if res is None:
                raise HTTPException(status_code=404, detail=_NOT_FOUND)
            return {"session_id": res["session_id"], "profile": owner,
                    "entries": res["entries"], "pagination": res["pagination"]}

    def _read(db):
        sid = _timeline_session_id(db, session_id, owner)
        return {"session_id": sid, "profile": owner,
                **read_timeline(db, sid, limit=limit, after_row_id=after_row_id)}

    return await asyncio.to_thread(_with_db, profile, _read, read_only=True)


@manage_router.get("/api/sessions/{session_id}/messages/around")
async def get_session_messages_around(
    session_id: str, row_id: int = Query(..., ge=1), profile: Optional[str] = None,
    limit: int = Query(120, ge=1, le=120),
):
    """Bounded display page starting at a timeline prompt; no intervening payloads."""
    from hermes_state_timeline import get_session_messages_around as read_around
    from hermes_cli import aurora_sessions

    owner = _serving_profile(profile)
    if aurora_sessions.is_aurora_sessions_enabled():
        try:
            prof = _cron_profile_home(profile)[0] if profile else None
            res = await asyncio.to_thread(
                aurora_sessions.get_session_messages_around,
                session_id,
                row_id=row_id,
                limit=limit,
                profile_name=prof,
            )
        except aurora_sessions.AuroraSessionsError as exc:
            if aurora_sessions.is_aurora_primary_enabled():
                raise HTTPException(status_code=503, detail=str(exc)) from exc
            _log.warning("GET /api/sessions/%s/messages/around Aurora failed, falling back to SQLite: %s", session_id, exc)
        else:
            if res is None:
                raise HTTPException(status_code=404, detail="Prompt not found")
            projected = await asyncio.to_thread(
                _project_for_display, res["messages"], home=_history_profile_home(profile))
            return {"session_id": res["session_id"], "profile": owner,
                    "messages": projected, "pagination": res["pagination"]}

    def _read(db):
        sid = _timeline_session_id(db, session_id, owner)
        page = read_around(db, sid, row_id, limit=limit)
        if page is None:
            raise HTTPException(status_code=404, detail="Prompt not found")
        return {"session_id": sid, "profile": owner, **page}

    result = await asyncio.to_thread(_with_db, profile, _read, read_only=True)
    result["messages"] = await asyncio.to_thread(
        _project_for_display, result["messages"], home=_history_profile_home(profile))
    return result


@manage_router.post("/api/sessions/{session_id}/background-processes/{process_id}/stop")
async def stop_session_background_process(session_id: str, process_id: str, body: BackgroundProcessStop):
    """Kill one live background process the sidebar row ``session_id`` (plus the
    lineage ids in ``session_ids``) owns: the Stop button on the row's process
    badge. 404 when no such process belongs to the row. [daveey]"""
    result = await asyncio.to_thread(stop_session_process, process_id, [session_id, *body.session_ids])
    if result.get("status") == "not_found":
        raise HTTPException(status_code=404, detail=result.get("error") or "no such process")
    if result.get("status") == "error":
        raise HTTPException(status_code=409, detail=result.get("error") or "stop failed")
    return {"ok": True, "status": result.get("status"), "process_id": process_id}


@manage_router.delete("/api/sessions/{session_id}")
async def delete_session_endpoint(session_id: str, request: Request, profile: Optional[str] = None,
                                  request_id: Optional[str] = None, expected_revision: Optional[int] = None,
                                  expected_generation: Optional[int] = None):
    from hermes_cli.web_server_sessions import _mutate_session_request
    from hermes_state import SessionDB
    try:
        result = await _mutate_session_request(request, profile, session_id,
            request_id=request_id, expected_revision=expected_revision,
            expected_generation=expected_generation, operation='delete', payload={})
    except HTTPException as exc:
        # Already-absent is an idempotent success: the desktop optimistically removes the row
        # and RESTORES it on any error, so a 404 resurrected ghost rows (a row deleted by
        # another client between the sidebar snapshot and this DELETE). An exact retry of the
        # caller's own committed request never reaches here: mutate_session checks the receipt
        # before resolving the id, so it replays that receipt (or 409s on a changed digest).
        # The authority also answers ``not_found`` for an EXISTING cold row it cannot restore
        # (e.g. an API-server row without its binding); that row was not deleted, so only a
        # genuinely absent id is the idempotent success.
        if exc.status_code == 404 and exc.detail == 'not_found' and await asyncio.to_thread(
                _with_db, profile, lambda db: db.get_session(session_id) is None, read_only=True):
            return {"ok": True, "already_absent": True}
        raise
    # The canonical delete retires rows only: scrub each deleted session's on-disk artifacts
    # (secret-bearing ``session_<id>.json`` snapshots, ``request_dump_<id>_*.json``) as the CLI
    # delete path does (#60207). Idempotent, so an exact retry of the receipt repeats it safely.
    sessions_dir = _session_files_dir(profile)
    for sid in result.get('deleted_ids') or ():
        await asyncio.to_thread(SessionDB._remove_session_files, sessions_dir, str(sid))
    from hermes_cli.aurora_sessions import is_aurora_sessions_enabled, sync_delete_sessions
    if is_aurora_sessions_enabled():
        await asyncio.to_thread(sync_delete_sessions, result.get('deleted_ids') or [session_id])
    return result


def _owner_db_for(request: Request, profile: Optional[str]):
    """The live owner's own store for *profile* when a composed gateway serves it, else None."""
    runner = getattr(request.app.state, "gateway_runner", None)
    if runner is None:
        return None
    from gateway.session_authorities import authority_for_home
    from hermes_state import _default_db_path
    home = Path(_cron_profile_home(profile)[1]) if profile else Path(_default_db_path()).parent
    authority = authority_for_home(runner, home)
    return getattr(authority, "db", None)


@manage_router.post("/api/sessions/owner-backfill")
async def backfill_session_owner_profiles(body: SessionOwnerBackfill, request: Request):
    """Stamp legacy ``profile_name = NULL`` rows with the serving-profile identity.

    A multi-connection Desktop fails closed on unowned rows.  Each ``state.db``
    belongs to exactly one profile, so this is a single-match, idempotent
    backfill (non-NULL owners are never overwritten).

    That was fine while one backend served everything, but a Desktop with registry topology (≥2 registered
    connections) fails closed on unowned rows by design — leaving every pre-campaign session unresumable
    with no migration path. Each profile's ``state.db`` belongs to exactly one profile, so stamping that
    store's own name is a single-match backfill, never a guess; the value written is the SAME
    serving-profile identity the list endpoints already stamp onto outgoing rows (``row_profile`` in
    ``get_sessions``). See #95407.
    """
    stamp = _serving_profile(body.profile)

    def answer(stamped):
        if stamped:
            _log.info(
                "owner-backfill: stamped %d legacy NULL-profile session row(s) with profile %r",
                stamped, stamp)
        return {"ok": True, "stamped": stamped, "profile": stamp}

    def offline_stamp():
        with http_failure(
            "POST /api/sessions/owner-backfill failed", 500, detail="Internal server error"):
            return _with_db(body.profile, lambda db: db.backfill_null_session_profiles(stamp),
                            read_only=False)

    if getattr(request.app.state, "gateway_runner", None) is None:
        # A backend not composed with the gateway (Desktop's SSH-isolated serve): the live owner
        # stamps its own store; with no owner the offline maintenance-lock write runs.
        async def offline():
            return answer(await asyncio.to_thread(offline_stamp))
        return await _on_live_owner(request, body.profile, offline)

    with http_failure(
        "POST /api/sessions/owner-backfill failed", 500, detail="Internal server error"):
        owner_db = _owner_db_for(request, body.profile)
    if owner_db is None:
        return answer(await asyncio.to_thread(offline_stamp))
    # A live gateway owns this store: it is the only writer (the offline maintenance lock
    # would 409 every Desktop boot), so the idempotent stamp runs on its own connection.
    with http_failure(
        "POST /api/sessions/owner-backfill failed", 500, detail="Internal server error"):
        stamped = await asyncio.to_thread(owner_db.backfill_null_session_profiles, stamp)
    return answer(stamped)


@manage_router.patch("/api/sessions/{session_id}")
async def rename_session_endpoint(session_id: str, body: SessionRename, request: Request):
    """Title and sidebar flags share one authoritative revision and receipt."""
    from hermes_cli.web_server_sessions import _mutate_session_request
    payload = {key: getattr(body, key) for key in ('title', 'archived', 'hidden', 'pinned', 'unread')
               if getattr(body, key) is not None}
    result = await _mutate_session_request(request, body.profile, session_id,
        request_id=body.request_id, expected_revision=body.expected_revision,
        expected_generation=body.expected_generation, operation='sidebar', payload=payload)
    from hermes_cli.aurora_sessions import is_aurora_sessions_enabled, sync_upsert_session
    if is_aurora_sessions_enabled() and payload:
        patch: dict = {}
        if 'title' in payload:
            t = str(payload['title'] or '').strip()
            if t:
                patch['title'] = t
            else:
                patch['clear_title'] = True
        for flag in ('archived', 'hidden', 'pinned'):
            if flag in payload:
                patch[flag] = bool(payload[flag])
        if 'unread' in payload:
            patch['last_read_at'] = 0.0 if payload['unread'] else time.time()
        if patch:
            prof = _serving_profile(body.profile)
            await asyncio.to_thread(sync_upsert_session, session_id, profile_name=prof, **patch)
    return result


def _own_profile_name_for_multiplexer(home: Path, control_home: Optional[str]) -> Optional[str]:
    """[daveey] The profile name a forward must carry when a multiplexer (another home) serves *home*,
    else None. The owner routes on the request's ``profile`` and takes its own default store without
    one, so a named-profile backend names itself; a home no profile name resolves to refuses (503)."""
    if Path(control_home or home).resolve() == home.resolve():
        return None
    name = _cron_default_profile()
    try:
        named = Path(_cron_profile_home(name)[1]).resolve() == home.resolve()
    except (HTTPException, ValueError, OSError):
        named = False
    if not named:
        _log.warning("owner forward: no profile name resolves to %s (served by %s)", home, control_home)
        raise HTTPException(status_code=503, detail="owner_unreachable")
    return name


async def _on_live_owner(request: Request, profile: Optional[str], offline: Callable):
    """[daveey] Run a session write on the live gateway owner from a backend not composed with it.

    Desktop's SSH-isolated ``serve`` (and a standalone dashboard) has no owner store to write on, and
    the offline maintenance lock always loses to a running gateway, so every write there 409'd
    ("Exclusive maintenance refused"). The owner serves the same route on its own store: this replays
    the request on its HTTP API with a single-use ``native-http`` ticket minted on the control socket
    that just identified it (pinned to the profile's home, as ``_mutate_via_gateway_owner`` does).
    With no endpoint, ``offline()`` (the maintenance-lock path) decides; when that loses to an owner
    discovery saw but could not reach (starting, draining, a control timeout), it answers a retryable
    503 with discovery's reason rather than the bare 409. A composed gateway never forwards (no loop).
    An owner 401/403 is a refusal of this forward, never of the caller's credentials: Desktop
    rotates its token on a 401/403, so it answers 503 too."""
    from dataclasses import replace
    from fastapi.responses import JSONResponse, Response
    from gateway.runtime_ownership import OwnershipConflict
    from hermes_cli.gateway_client import _session_ticket
    from hermes_cli.gateway_runtime import gateway_profile_home
    from hermes_cli.session_owner_discovery import discover_session_owner, owner_unavailable_detail
    from hermes_constants import get_hermes_home
    from hermes_state import _default_db_path
    import httpx

    home = Path(_cron_profile_home(profile)[1]) if profile else Path(_default_db_path()).parent
    discovery = await discover_session_owner(home)
    endpoint = discovery.endpoint
    if endpoint is None:
        try:
            return await offline()
        except HTTPException as exc:
            if discovery.state == "absent" or not isinstance(exc.__cause__, OwnershipConflict):
                raise
            raise HTTPException(status_code=503, detail=owner_unavailable_detail(discovery, exc.detail)) from exc
    if not getattr(endpoint, "control_home", True):
        # A standalone profile gateway answered on its own socket: mint there, never on the launch home's.
        endpoint = replace(endpoint, control_home=str(home.expanduser().resolve()))
    params, content = dict(request.query_params), await request.body()
    name = None if profile is not None else await asyncio.to_thread(
        _own_profile_name_for_multiplexer, home, endpoint.control_home)
    if name is not None:
        if request.method == "GET":
            params["profile"] = name
        else:
            content = json.dumps({**json.loads(content or b"{}"), "profile": name}).encode()
    try:
        ticket = await asyncio.to_thread(
            _session_ticket, gateway_profile_home(get_hermes_home()), endpoint, purpose="native-http")
        async with httpx.AsyncClient(trust_env=False, timeout=30) as client:
            answer = await client.request(
                request.method, endpoint.api_origin + request.url.path, params=params, content=content,
                headers={"X-Hermes-Gateway-Ticket": ticket, "Content-Type": "application/json"})
    except Exception as exc:  # transport or mint failure on an owner discovery just identified
        _log.warning("owner forward %s %s failed: %s", request.method, request.url.path, exc)
        raise HTTPException(status_code=503, detail="owner_unreachable") from exc
    if answer.status_code in (401, 403):
        _log.warning("owner forward %s %s refused by the owner: %s %s", request.method, request.url.path,
                     answer.status_code, answer.text[:200])
        raise HTTPException(status_code=503, detail="owner_unreachable")
    try:
        return JSONResponse(status_code=answer.status_code, content=answer.json())
    except ValueError:
        return Response(status_code=answer.status_code, content=answer.content,
                        media_type=answer.headers.get("content-type"))


async def _write_on_owner(request: Request, profile: Optional[str], fn: Callable):
    """[daveey] A single-row write: on the live owner's own store when a composed gateway serves the
    profile, forwarded to the live owner from a backend that isn't composed with it, else under the
    offline maintenance lock. A running gateway always holds that lock, so taking it there 409s
    every write ("Exclusive maintenance refused") — same split as owner-backfill."""
    owner_db = _owner_db_for(request, profile)
    if owner_db is not None:
        return await asyncio.to_thread(fn, owner_db)

    async def offline():
        return await asyncio.to_thread(_with_db, profile, fn, read_only=False)

    if getattr(request.app.state, "gateway_runner", None) is not None:
        return await offline()
    return await _on_live_owner(request, profile, offline)


@manage_router.post("/api/sessions/{session_id}/mute")
async def mute_session_endpoint(session_id: str, body: SessionMute, request: Request):
    """[daveey] Server-side mute (Desktop ⌘B park): stored on the lineage and reflected in the outcome."""
    from hermes_cli import aurora_sessions

    if aurora_sessions.is_aurora_primary_enabled():
        prof = _cron_profile_home(body.profile)[0] if body.profile else None
        res = await asyncio.to_thread(aurora_sessions.mute_session, session_id, bool(body.muted), profile_name=prof)
        if res is None:
            raise HTTPException(status_code=404, detail=_NOT_FOUND)
        return {"ok": True, "muted": bool(body.muted), "outcome": res.get("outcome")}
    from hermes_state_outcome import set_muted

    def _mute(db):
        sid = _resolve_session_id(db, session_id)
        if not sid:
            raise HTTPException(status_code=404, detail=_NOT_FOUND)
        return {"ok": True, "muted": body.muted, "outcome": set_muted(sid, body.muted, db=db)}

    return await _write_on_owner(request, body.profile, _mute)


@manage_router.post("/api/sessions/{session_id}/stripe-report")
async def stripe_report_endpoint(session_id: str, body: SessionStripeReport):
    """[daveey] The Desktop's reason for painting this row (red ``stuck`` inputs), kept for the agent and the log.
    A body that names a ``surface`` is a committed paint: it is kept too, and compared with the stored status only
    at that status's exact owner and revision (``comparison``); another owner's paint is refused (409)."""
    from hermes_cli import desktop_stripe_report

    def _record(db):
        sid = _resolve_session_id(db, session_id) or session_id
        from hermes_state_outcome import get_outcome
        if body.surface is None:  # the red-edge reasons report: unqualified, never compared
            entry = desktop_stripe_report.record(Path(db.db_path).parent, sid, body.stripe, body.reasons,
                                                 previous=body.previous)
            return {"ok": True, "report": entry}
        canonical = (get_outcome(sid, db=db) or {}).get("status")
        observation = body.model_dump()
        comparison = desktop_stripe_report.compare(canonical, observation)
        if comparison["state"] == "refused":
            raise HTTPException(status_code=409, detail="stripe_report_wrong_owner")
        entry = desktop_stripe_report.record(Path(db.db_path).parent, sid, body.stripe, body.reasons,
                                             previous=body.previous, observation=observation)
        # Arrival is not paint order: a delayed mount may arrive after its unmount/new lifetime.
        if body.surface in desktop_stripe_report.SURFACES:
            current = desktop_stripe_report.surface_observations(Path(db.db_path).parent, [sid], canonical)
            comparison = {k: v for k, v in current[body.surface].items() if k != "observation"}
        return {"ok": True, "report": entry, "comparison": comparison}

    # Paint diagnostics must not queue behind unrelated default-executor work. Keep the
    # complete append/comparison in a bounded lane; overload is an explicit 503, never a
    # successful reply before the evidence has been recorded and compared.
    return await run_in_lane("stripe", _with_db, body.profile, _record, read_only=True)


@manage_router.get("/api/sessions/{session_id}/outcome")
async def get_session_outcome_endpoint(session_id: str, request: Request, refresh: bool = False,
                                       profile: Optional[str] = None, surfaces: bool = False):
    """[daveey] The chat's stored outcome; ``refresh=1`` re-derives and stores it first. ``surfaces=1`` adds what
    each mounted Desktop surface last painted, compared with the stored status at its exact revision."""
    from hermes_cli import aurora_sessions

    if aurora_sessions.is_aurora_sessions_enabled() and not surfaces:
        try:
            prof = _cron_profile_home(profile)[0] if profile else None
            res = await asyncio.to_thread(aurora_sessions.get_session_outcome, session_id, profile_name=prof)
        except aurora_sessions.AuroraSessionsError as exc:
            if aurora_sessions.is_aurora_primary_enabled():
                raise HTTPException(status_code=503, detail=str(exc)) from exc
            _log.warning("GET /api/sessions/%s/outcome Aurora failed, falling back to SQLite: %s", session_id, exc)
        else:
            if res is None:
                raise HTTPException(status_code=404, detail=_NOT_FOUND)
            return {"session_id": res["session_id"], "outcome": res.get("outcome")}
    from hermes_state_outcome import get_outcome, refresh_outcome

    def _read(db):
        sid = _resolve_session_id(db, session_id)
        if not sid:
            raise HTTPException(status_code=404, detail=_NOT_FOUND)
        if refresh:
            from hermes_cli.sessions_cmd_outcome import ensure_outcome_hooks

            ensure_outcome_hooks()
        outcome = refresh_outcome(sid, "manual", db=db) if refresh else get_outcome(sid, db=db)
        if not surfaces:
            return {"session_id": sid, "outcome": outcome}
        from hermes_cli.sessions_cmd_outcome import _surface_reports
        return {"session_id": sid, "outcome": outcome, "desktop_surfaces": _surface_reports(db, sid, outcome)}

    if refresh:
        return await _write_on_owner(request, profile, _read)
    return await asyncio.to_thread(_with_db, profile, _read, read_only=True)


def _compact_json(obj) -> str:
    return json.dumps(jsonable_encoder(obj), ensure_ascii=False, separators=(",", ":"))


@manage_router.get("/api/sessions/{session_id}/export")
async def export_session_endpoint(session_id: str, profile: Optional[str] = None):
    """Stream a single session (metadata + messages) as JSON."""
    def _prepare_export(db):
        sid = _resolve_session_id(db, session_id)
        return (sid, db.get_session(sid)) if sid else None

    prepared = await asyncio.to_thread(_with_db, profile, _prepare_export, read_only=True)
    if prepared is None or prepared[1] is None:
        raise HTTPException(status_code=404, detail=_NOT_FOUND)

    sid, session = prepared

    def _stream_export():
        db = _open_session_db_for_profile(profile, read_only=True)
        try:
            yield _compact_json(session)[:-1] + ',"messages":['
            # Keyset pagination (id > last_seen): O(n) total over the
            # transcript, vs OFFSET's O(n²) on huge sessions. Every row with its
            # active/compacted flags, so re-importing restores compacted history as archived.
            last_id, first = 0, True
            while True:
                messages = db.get_messages(sid, limit=500, after_id=last_id, include_inactive=True)
                for message in messages:
                    yield ("" if first else ",") + _compact_json(message)
                    first = False
                last_id = messages[-1].get("id") if len(messages) == 500 else None
                if last_id is None:  # short page, or cannot keyset without row ids
                    break
            yield "]}"
        finally:
            db.close()

    return StreamingResponse(_stream_export(), media_type="application/json")


@manage_router.post("/api/sessions/prune")
async def prune_sessions_endpoint(body: SessionPrune):
    """Delete ended sessions matching filters without blocking the event loop."""
    if body.dry_run:
        return await asyncio.to_thread(_prune_sessions, body)
    # Same destructive rule as the rest of the family; a dry run deletes nothing, so it
    # keeps working unnamed (it is the preview the confirm dialog reads).
    body = body.model_copy(update={
        "profile": destructive_profile(body.profile, "POST /api/sessions/prune")})
    from hermes_cli.web_server_sessions import _with_session_maintenance
    return await asyncio.to_thread(_with_session_maintenance, body.profile, _prune_sessions, body)
