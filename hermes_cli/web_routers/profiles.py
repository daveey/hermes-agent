"""Profiles dashboard routes.

Two routers because route order matters: ``sessions_router`` (/api/profiles/sessions*,
projects/tree, pull-requests) was registered long before the generic
``/api/profiles/{name}`` routes on ``router``; the original global registration order is
preserved rather than relying on Starlette's literal-before-param matching.

Shared helpers are reached via the late-binding seam in :mod:`hermes_cli.web_deps`
so a test's ``monkeypatch.setattr(<owning module>, "_helper", ...)`` keeps working.
"""

import asyncio
import contextlib
import copy
import functools
from hermes_cli.web_read_coalescing import coalesced_read
from hermes_cli.web_thread_lanes import lane_runner, run_in_lane
from hermes_cli import loop_accounting as _la  # [daveey] per-route pass accounting
from hermes_cli import sessions_display_carry as _display_carry  # [daveey] successor boot carry (legacy writer)
from hermes_cli.web_json_response import encoded_in_thread, native_json_response, per_request_response
import inspect
import json
import logging
import re
import subprocess
import sys
import threading
import time
from collections import OrderedDict
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

from fastapi import APIRouter, HTTPException, Query

from hermes_cli.session_listing import (
    INTERACTIVE_SIDEBAR_SOURCES, MESSAGING_SIDEBAR_SOURCES, SUBAGENT_SOURCE,
    automated_listing_exclusion, automated_policy_key, automated_session_sources,
    sidebar_recents_sources, stamp_automated, subagent_listing_scope)
from hermes_cli.profile_session_scan_cache import ProfileSessionScanCache
from hermes_cli.sessions_fact_routes import ScopedSessionsRoutes
from hermes_cli import sessions_projection
from hermes_cli.web_deps import late
from hermes_cli.config import get_process_hermes_home
from hermes_cli.isolated_scope import scope_to_launch_profile
from hermes_cli.profiles import ProfileIdentitySettlementPending
from hermes_cli.kanban_session_activity import annotate_kanban_activity as _raw_annotate_kanban_activity, one_annotation_snapshot
from hermes_cli.cron_session_activity import annotate_cron_activity as _raw_annotate_cron_activity
from hermes_cli.goal_session_activity import annotate_goal_activity as _raw_annotate_goal_activity
from hermes_cli.process_session_activity import annotate_background_activity as _raw_annotate_background_activity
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
from hermes_cli.web_server_profiles import (
    _fallback_profile_dicts, _hub_action_name,
)
from hermes_cli.web_server_sessions import _open_session_db_at_path
from hermes_state_health import STORAGE_CORRUPT, note_storage_error, storage_state
from starlette.concurrency import run_in_threadpool
from hermes_cli.web_models import (
    ProfileCreate, ProfileActiveUpdate, ProfileExport, ProfileImport, ProfileRename,
    ProfileSoulUpdate, ProfileDescriptionUpdate, ProfileModelUpdate, ProfileDescribeAuto,
    SessionPrScanBody)
from hermes_cli.web_server_profiles import _hermes_home_scope
from hermes_cli.profile_provision import write_profile_model as _write_profile_model

# Same logger the handlers used before extraction (identical logger object).
_log = logging.getLogger("hermes_cli.web_server")

# A per-profile read failure is not an empty session list. The sidebar slice for
# that profile is a failed load (``failed`` + ``retry``) so Desktop can offer Retry
# instead of "No sessions yet". A successful read of zero rows still returns
# ``sessions: []``. Warn once per (profile, message) per process so a persistent
# failure is loud in errors.log without turning every sidebar poll into spam.
_profile_read_warned: set = set()


def _warn_profile_read_error(profile: str, exc: Exception) -> None:
    key = (profile, str(exc))
    if key in _profile_read_warned:
        return
    _profile_read_warned.add(key)
    _log.warning("profile session read failed for %r (reported only in the response "
                 "errors array): %s", profile, exc)

sessions_router = APIRouter()
router = APIRouter()

# Late-bound web_server helpers (resolved at call time; cycle-safe, monkeypatch-transparent).
_cron_profile_home = late("_cron_profile_home", "hermes_cli.web_server_cron")
_resolve_profile_dir = late("_resolve_profile_dir", "hermes_cli.web_server_profiles")
_spawn_hermes_action = late("_spawn_hermes_action", "hermes_cli.web_server_gateway")

# ---------------------------------------------------------------------------
# Profile management endpoints (minimal — list/create/rename/delete + SOUL.md)
# ---------------------------------------------------------------------------


def _profile_to_dict(info) -> dict[str, Any]:
    attr = functools.partial(getattr, info)
    return {
        "name": attr("name", ""), "path": str(attr("path", "")),
        "is_default": bool(attr("is_default", False)),
        "model": attr("model", None), "provider": attr("provider", None),
        "has_env": bool(attr("has_env", False)),
        "skill_count": int(attr("skill_count", 0) or 0),
        "gateway_running": bool(attr("gateway_running", False)),
        "description": attr("description", "") or "",
        "description_auto": bool(attr("description_auto", False)),
        "display_name": attr("display_name", "") or "",
        "bot_title": attr("bot_title", "") or "",
        # The Desktop's roster of a SECONDARY connection takes Bot Mode sections from here.
        "ui_meta": attr("ui_meta", {}) or {},
        "distribution_name": attr("distribution_name", None),
        "distribution_version": attr("distribution_version", None),
        "distribution_source": attr("distribution_source", None),
        "has_alias": attr("alias_path", None) is not None}


def _profile_setup_command(name: str) -> str:
    """Return the shell command used to configure a profile in the CLI."""
    _resolve_profile_dir(name)
    return "hermes setup" if name == "default" else f"{name} setup"


# Returned by the offloaded file readers below to mean "the file is not there", which a plain
# ``None`` cannot express: ``desktop.json`` may legitimately hold the document ``null``.
_MISSING = object()


@contextlib.contextmanager
def _profile_errors(log_msg: str, *args, not_found=(FileNotFoundError,),
                    bad_request=(ValueError,)):
    """Map hermes_cli.profiles exceptions to HTTP: ``not_found`` -> 404, ``bad_request`` -> 400
    (in that order), anything else is logged with ``log_msg`` -> 500. HTTPException passes, and so
    does ``ProfileIdentitySettlementPending`` — a typed partial success the calling endpoint (the
    delete route) owns; it must not flatten into the generic 500."""
    try:
        yield
    except HTTPException:
        raise
    except not_found as e:
        raise HTTPException(status_code=404, detail=str(e))
    except bad_request as e:
        raise HTTPException(status_code=400, detail=str(e))
    except ProfileIdentitySettlementPending:
        raise
    except Exception as e:
        _log.exception(log_msg, *args)
        raise HTTPException(status_code=500, detail=str(e))


async def _read_off_loop(read, label: str, errors):
    """``read()`` on a worker thread; ``errors`` become ``500 "Could not read <label>: e"``."""
    try:
        return await run_in_threadpool(read)
    except errors as e:
        raise HTTPException(status_code=500, detail=f"Could not read {label}: {e}")


def _best_effort(log_msg: str, *args, fn, default=None):
    """Run ``fn()``; on failure log ``log_msg`` with traceback and return ``default`` (the
    parent operation already succeeded, so never 500)."""
    try:
        return fn()
    except Exception:
        _log.exception(log_msg, *args)
        return default


def _profile_targets(log_label: str) -> list[tuple[str, Path]]:
    """(name, home) for every profile, falling back to ``default`` alone. Uses
    ``profiles_to_serve`` (pure directory read) instead of ``list_profiles``, which parses
    config/meta and probes gateways per profile — every caller here is a polled sidebar
    fan-out that only needs name/path (#114041)."""
    from hermes_cli import profiles as profiles_mod
    try:
        targets = list(profiles_mod.profiles_to_serve(multiplex=True, include_standalone=True, include_parked=True))
    except Exception:
        _log.exception("%s: profile enumeration failed", log_label)
        targets = []
    if not targets:
        targets.append(("default", profiles_mod.get_profile_dir("default")))
    # [daveey] D2: keep every profile's ranked-id memo resident across a fan-out (+4 for transient stores).
    import hermes_state_recency
    hermes_state_recency.reserve_stores(len(targets) + 4)
    return scope_to_launch_profile(targets, lambda target: target[0])


def _scoped_profile_targets(log_label: str, profile: Optional[str]) -> list[tuple[str, Path]]:
    """Every profile, or only ``profile``: a native grant may read just the profile it names,
    so the Desktop assembles the all-profiles view from one scoped read per profile."""
    scope = (profile or "all").strip() or "all"
    targets = _profile_targets(log_label)
    return targets if scope == "all" else [(name, home) for name, home in targets if name == scope]


def _tag_rows(rows: list[dict[str, Any]], name: str, now: float) -> list[dict[str, Any]]:
    """Stamp session rows with their owning profile and the 300s active heuristic; SQLite
    stores flags as 0/1 and the sidebar needs booleans."""
    for s in rows:
        s["profile"] = name
        s["is_default_profile"] = name == "default"
        s["is_active"] = (
            s.get("ended_at") is None and (now - s.get("last_active", s.get("started_at", 0))) < 300
        )
        s["archived"] = bool(s.get("archived"))
        s["pinned"] = bool(s.get("pinned"))
    return rows


def _recency(s: dict[str, Any]) -> Any:
    return s.get("last_active") or s.get("started_at") or 0


def _read_profile_db(name: str, home, errors: Optional[list[dict[str, str]]],
                     fn: Callable[[Any], Any]) -> Any:
    """``fn(db)`` against the profile's read-only state.db; None when the file is missing,
    the open fails or ``fn`` raises (warned once, recorded in ``errors`` when given).

    Read-only on the healthy path: this runs on every sidebar refresh, so it must not
    routinely DDL/write-lock another profile's live DB. A store that predates a schema addition
    gets the missing declared tables/columns ONCE from the open helper, and only while no gateway
    owns it; an owned store is reported in ``errors`` with the restart remedy (#140315)."""
    db_path = Path(home) / "state.db"
    from hermes_cli.aurora_sessions import is_aurora_primary_enabled
    primary_mode = is_aurora_primary_enabled()
    if not primary_mode and not db_path.exists():
        return None
    db = None
    try:
        if primary_mode:
            from hermes_state import SessionDB
            db = SessionDB(db_path=db_path, read_only=True)
        else:
            db = _open_session_db_at_path(db_path, read_only=True)
        return fn(db)
    except Exception as exc:
        # An open that dies on a damaged file never reaches SessionDB's read helpers.
        note_storage_error(db_path, exc)
        _warn_profile_read_error(name, exc)
        if errors is not None:
            errors.append({"profile": name, "error": str(exc)})
        return None
    finally:
        if db is not None:
            db.close()


def _corrupt_profile_stores(targets) -> dict[str, str]:
    """``{profile: "corrupt"}`` for every scanned profile whose state.db this process has latched
    as structurally corrupt (``hermes_state_health``). Lets Desktop tell an empty or partial list
    from a damaged store, including when some reads still succeed (#72046)."""
    return {name: STORAGE_CORRUPT for name, home in targets
            if storage_state(Path(home) / "state.db") == STORAGE_CORRUPT}


# Sidebar scan cache TTL: short enough that the UI never shows meaningfully stale data, long
# enough to coalesce the desktop's reconnect/focus/change poll bursts into one scan.
_SIDEBAR_CACHE_TTL_SECONDS = 5.0
_SIDEBAR_CACHE_MAX_ENTRIES = 32
_SIDEBAR_PROFILE_CACHE_MAX_ENTRIES = 256
_SIDEBAR_PROFILE_CACHE = OrderedDict()
_SIDEBAR_PROFILE_CACHE_LOCK = threading.Lock()


def _stat_fingerprint(path: Path):
    """Return identity + mutation metadata without opening the file."""
    try:
        stat = path.stat()
    except OSError:
        return None
    return (stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns)


def _sidebar_db_fingerprint(db_path: Path):
    """Track SQLite content changes through the main DB and its WAL."""
    return (_stat_fingerprint(db_path), _stat_fingerprint(Path(f"{db_path}-wal")))


def _sidebar_profile_cache_get(key):
    with _SIDEBAR_PROFILE_CACHE_LOCK:
        value = _SIDEBAR_PROFILE_CACHE.get(key)
        if value is None:
            return None
        _SIDEBAR_PROFILE_CACHE.move_to_end(key)
        return copy.deepcopy(value)


def _sidebar_profile_cache_put(key, value):
    db_path, fingerprint = key[:2]
    snapshot = copy.deepcopy(value)
    with _SIDEBAR_PROFILE_CACHE_LOCK:
        # A changed DB/WAL obsoletes every older parameter variant for that profile; drop
        # them eagerly rather than waiting for LRU pressure.
        for existing in [k for k in _SIDEBAR_PROFILE_CACHE
                         if k[0] == db_path and k[1] != fingerprint]:
            _SIDEBAR_PROFILE_CACHE.pop(existing, None)
        _SIDEBAR_PROFILE_CACHE[key] = snapshot
        _SIDEBAR_PROFILE_CACHE.move_to_end(key)
        while len(_SIDEBAR_PROFILE_CACHE) > _SIDEBAR_PROFILE_CACHE_MAX_ENTRIES:
            _SIDEBAR_PROFILE_CACHE.popitem(last=False)


def _sidebar_profile_cache_clear():
    with _SIDEBAR_PROFILE_CACHE_LOCK:
        _SIDEBAR_PROFILE_CACHE.clear()


def _profile_state_db(home) -> Path:
    return Path(home) / "state.db"


def _slice_has_rows(slices: dict[str, Any]) -> bool:
    return any(slices.get(key) for key in ("recents", "cron", "messaging"))


def _retryable_profile_errors(errors: list[dict[str, str]], scanned) -> list[dict[str, str]]:
    """Scan failures Retry can re-attempt. A latched corrupt store has its own notice."""
    corrupt = set(_corrupt_profile_stores(scanned))
    return [dict(err) for err in errors if err.get("profile") not in corrupt]


def _sidebar_singleflight_cache(func):
    """Coalesce concurrent sidebar scans and briefly reuse their response.

    Every uncached refresh opens every profile database; desktop poll bursts overlap identical
    scans in AnyIO worker threads, starving the uvicorn loop for the GIL. The TTL bounds UI
    staleness; the single-flight lock guarantees one expensive scan at a time. Cached values
    are copied on store and hit so serialization or a caller cannot mutate shared state.
    """
    signature = inspect.signature(func)
    cache = OrderedDict()
    cache_lock = threading.Lock()
    refresh_lock = threading.Lock()
    miss = object()

    def _lookup(key):
        now = time.monotonic()
        with cache_lock:
            item = cache.get(key)
            if item is None or now >= item[0]:
                cache.pop(key, None)
                return miss
            cache.move_to_end(key)
            return copy.deepcopy(item[1])

    @functools.wraps(func)
    def wrapped(*args, **kwargs):
        ttl = _SIDEBAR_CACHE_TTL_SECONDS
        bound = signature.bind(*args, **kwargs)
        bound.apply_defaults()
        if ttl <= 0 or bound.arguments.get("list_slices") is True:
            return func(*args, **kwargs)

        key = tuple(bound.arguments.items())
        cached = _lookup(key)
        if cached is not miss:
            return cached

        # Direct synchronous callers still share the refresh lock. HTTP contenders
        # are admitted asynchronously below, before consuming a worker slot.
        with refresh_lock:
            cached = _lookup(key)
            if cached is not miss:
                return cached
            result = func(*args, **kwargs)
            # A 200 carrying errors[] is a FAILED profile scan, not a successful empty page.
            # Caching it would hold the empty recents in front of a store that has already
            # recovered, for the whole TTL.
            if isinstance(result, dict) and result.get("errors"):
                return result
            try:
                snapshot = copy.deepcopy(result)
            except Exception:
                _log.exception("sidebar response could not be cached")
                return result
            with cache_lock:
                cache[key] = (time.monotonic() + ttl, snapshot)
                cache.move_to_end(key)
                while len(cache) > _SIDEBAR_CACHE_MAX_ENTRIES:
                    cache.popitem(last=False)
            return result

    # The HTTP path JSON-encodes in the worker thread (web_json_response), never on the loop.
    # Misses read state.db per profile: the sessions lane. A fresh hit is an in-memory copy: control, so it
    # never queues behind a slow miss. (web_thread_lanes) [daveey]
    admitted = coalesced_read(encoded_in_thread(wrapped), thread_runner=lane_runner("sessions"))

    def _lookup_encoded(key):
        cached = _lookup(key)
        return cached if cached is miss else native_json_response(cached)

    @functools.wraps(admitted)
    async def http_endpoint(*args, **kwargs):
        # Fresh hits must not queue behind an unrelated slow cache miss.
        if _SIDEBAR_CACHE_TTL_SECONDS > 0:
            bound = signature.bind(*args, **kwargs)
            bound.apply_defaults()
            cached = await run_in_lane("control", _lookup_encoded, tuple(bound.arguments.items()))
            if cached is not miss:
                return per_request_response(cached)
        return per_request_response(await admitted(*args, **kwargs))

    wrapped.http_endpoint = http_endpoint
    return wrapped


def _csv_list(value: Optional[str]) -> list[str]:
    return [s.strip() for s in (value or "").split(",") if s.strip()]


def _aurora_profile_automated_policy(
    pname: str, profile_homes: dict[str, Path], cache: dict[str, Any],
) -> Any:
    """Resolve ``automated_session_sources`` for an Aurora row's owning profile.

    When *pname* is absent from local *profile_homes* (e.g., an Aurora-only bot profile)
    but the ``default`` root home is known, resolve against ``<default>/profiles/<pname>``
    so root ``sessions.sidebar_profiles`` still classifies unlisted profiles as automated.
    """
    if pname not in cache:
        home = profile_homes.get(pname)
        if home is None and pname != "default":
            default_home = profile_homes.get("default")
            if default_home is not None:
                home = Path(default_home) / "profiles" / pname
        cache[pname] = automated_session_sources(home) if home is not None else ()
    return cache[pname]


def _stamp_aurora_rows(
    rows: list[dict[str, Any]], profile_homes: dict[str, Path], auto_cache: dict[str, Any],
) -> list[dict[str, Any]]:
    """Stamp ``automated`` on Aurora rows using each row's owning profile policy."""
    for row in rows:
        pname = str(row.get("profile") or row.get("profile_name") or "default")
        policy = _aurora_profile_automated_policy(pname, profile_homes, auto_cache)
        stamp_automated([row], automated_sources=policy)
    return rows


def _aurora_sidebar_profile_extras(
    profile_homes: dict[str, Path],
    recents_exclude_list: list[str],
    auto_cache: dict[str, Any],
) -> list[tuple[str, list[str], list[str], bool]]:
    """Per-profile non-canonical ``interactive_sources`` / ``show_subagents`` queries needed
    beyond the canonical global ``recents`` query. Strictly disjoint from
    ``INTERACTIVE_SIDEBAR_SOURCES`` so rows and totals never double-count canonical chats."""
    canonical = set(INTERACTIVE_SIDEBAR_SOURCES)
    excluded = set(recents_exclude_list)
    extras: list[tuple[str, list[str], list[str], bool]] = []
    for pname, phome in profile_homes.items():
        pol = _aurora_profile_automated_policy(pname, profile_homes, auto_cache)
        extra_sources = [
            src for src in sidebar_recents_sources(pol, include_subagents=False)
            if src not in canonical and src not in excluded
        ]
        inc_sub, _ = subagent_listing_scope(phome, exclude_sources=recents_exclude_list or None)
        if inc_sub and SUBAGENT_SOURCE not in extra_sources:
            extra_sources.append(SUBAGENT_SOURCE)
        if not extra_sources:
            continue
        extra_exclude = (
            [s for s in recents_exclude_list if s != SUBAGENT_SOURCE]
            if inc_sub else recents_exclude_list
        )
        extras.append((pname, extra_sources, extra_exclude, inc_sub))
    return extras


def _fetch_aurora_sidebar_recents(
    aurora_sessions: Any,
    *,
    recents_scope: str,
    prof_filter: str | None,
    limit: int,
    profile_homes: dict[str, Path],
    recents_exclude_list: list[str],
    auto_cache: dict[str, Any],
) -> tuple[list[dict[str, Any]], dict[str, int]]:
    """Fetch Aurora ``recents`` rows and per-profile totals without cross-profile leaks or
    subagent LIMIT starvation."""
    if recents_scope != "all":
        phome = profile_homes.get(recents_scope)
        pol = _aurora_profile_automated_policy(recents_scope, profile_homes, auto_cache)
        inc_sub, excl = (
            subagent_listing_scope(phome, exclude_sources=recents_exclude_list or None)
            if phome is not None else (False, recents_exclude_list or None)
        )
        res = aurora_sessions.list_sessions(
            profile_name=prof_filter, archived="exclude", order="recent",
            limit=limit, min_messages=1,
            sources=sidebar_recents_sources(pol, include_subagents=inc_sub),
            exclude_sources=excl or None,
            include_children=False, include_subagents=inc_sub,
        )
        return list(res["sessions"]), {str(k): int(v) for k, v in (res.get("profile_totals") or {}).items()}

    base_res = aurora_sessions.list_sessions(
        profile_name=None, archived="exclude", order="recent",
        limit=limit, min_messages=1,
        sources=list(INTERACTIVE_SIDEBAR_SOURCES),
        exclude_sources=recents_exclude_list or None,
        include_children=False, include_subagents=False,
    )
    rows = list(base_res["sessions"])
    seen_ids = {r.get("id") for r in rows}
    totals = {str(k): int(v) for k, v in (base_res.get("profile_totals") or {}).items()}
    for pname, extra_sources, extra_exclude, inc_sub in _aurora_sidebar_profile_extras(
        profile_homes, recents_exclude_list, auto_cache,
    ):
        extra_res = aurora_sessions.list_sessions(
            profile_name=pname, archived="exclude", order="recent",
            limit=limit, min_messages=1,
            sources=extra_sources,
            exclude_sources=extra_exclude or None,
            include_children=False, include_subagents=inc_sub,
        )
        for row in extra_res["sessions"]:
            rid = row.get("id")
            if rid not in seen_ids:
                rows.append(row)
                seen_ids.add(rid)
        extra_total = int((extra_res.get("profile_totals") or {}).get(pname, extra_res.get("total") or 0))
        if extra_total > 0:
            totals[pname] = totals.get(pname, 0) + extra_total
    return rows, totals


_PROFILE_SESSION_SCAN_LOCK = threading.Lock()
_PROFILE_SESSION_SCAN_CACHE = ProfileSessionScanCache()
# [daveey] The project tree's rows per profile, on their own lock: a tree scan of a large store must not hold up
# ``/api/profiles/sessions``' scans (t_01a21ab4eb964866).
_PROJECT_TREE_SCAN_LOCK = threading.Lock()
_PROJECT_TREE_SCAN_CACHE = ProfileSessionScanCache()


def _clone_tree_rows(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Copy ``project_tree_rows`` for one response: annotation and tree building stamp these dicts, and their only
    container values are small lists (``_lineage_ids``). Much cheaper than a deep copy of 2,000 rows."""
    return [{k: (copy.deepcopy(v) if isinstance(v, (list, dict, set)) else v) for k, v in row.items()}
            for row in rows]


def _read_serial_profile_db(name, home, errors, read, cache_key):
    # Keep PR476's serialization, including observer access across AnyIO threads.
    # Cache only DB projections; time/config/activity stamps remain per-request.
    with _PROFILE_SESSION_SCAN_LOCK:
        return _PROFILE_SESSION_SCAN_CACHE.read(
            home, cache_key, lambda: _read_profile_db(name, home, errors, read))


@_display_carry.offers("sessions")
@_la.accounted("route/profiles.sessions")
def get_profiles_sessions(
    # ``le=500`` caps the page size — this endpoint fans out across EVERY profile's state.db.
    # 500 (not 100) because desktop callers use limit=200 and the electron remote-merge
    # over-fetches ``limit + offset``.
    limit: int = Query(20, ge=0, le=500), offset: int = Query(0, ge=0), min_messages: int = 0,
    archived: str = "exclude", order: str = "recent", profile: str = "all",
    source: str | None = None, sources: str | None = None, exclude_sources: str | None = None, full: bool = False,
    automated: str = "include"):
    """Unified, read-only session list aggregated across ALL profiles: opens each profile's
    ``state.db`` directly (no dashboard backend per profile) and tags rows with their owning
    ``profile``. Rows omit ``system_prompt`` / ``model_config`` unless ``full=1`` — same
    projection as ``/api/sessions``. ``automated=exclude`` leaves out, per profile, the rows its
    own automated-source policy marks automated (a wholly automated profile contributes nothing)."""
    if archived not in ("exclude", "only", "include"):
        raise HTTPException(status_code=400, detail="archived must be one of: exclude, only, include")
    if automated not in ("include", "exclude"):
        raise HTTPException(status_code=400, detail="automated must be one of: include, exclude")
    if order not in ("created", "recent"):
        raise HTTPException(status_code=400, detail="order must be one of: created, recent")

    from hermes_cli import aurora_sessions

    if aurora_sessions.is_aurora_sessions_enabled():
        scope_profile = (profile or "all").strip() or "all"
        try:
            aurora_res = aurora_sessions.list_sessions(
                profile_name=None if scope_profile == "all" else scope_profile,
                archived=archived,
                order=order,
                offset=offset,
                limit=limit,
                min_messages=max(0, min_messages),
                source=source or None,
                sources=_csv_list(sources) or None,
                exclude_sources=_csv_list(exclude_sources) or None,
                include_children=False,
                include_subagents=False,
                full=full,
            )
        except aurora_sessions.AuroraSessionsError as exc:
            _log.warning("GET /api/profiles/sessions Aurora read failed, falling back to SQLite: %s", exc)
        else:
            rows = aurora_res["sessions"]
            profile_homes = {name: home for name, home in _profile_targets("GET /api/profiles/sessions")}
            auto_cache: dict[str, Any] = {}
            filtered_rows: list[dict[str, Any]] = []
            for row in rows:
                pname = str(row.get("profile") or row.get("profile_name") or "default")
                policy = _aurora_profile_automated_policy(pname, profile_homes, auto_cache)
                stamp_automated([row], automated_sources=policy)
                if automated == "exclude" and row.get("automated"):
                    continue
                filtered_rows.append(row)
            if not full:
                from hermes_cli.web_server_gateway import _strip_session_list_rows
                _strip_session_list_rows(filtered_rows)
            annotate_kanban_activity(filtered_rows, display=True)
            annotate_goal_activity(filtered_rows)
            annotate_cron_activity(filtered_rows)
            annotate_background_activity(filtered_rows)
            annotate_turn_activity(filtered_rows)
            annotate_subagent_activity(filtered_rows)
            annotate_review_wait(filtered_rows)
            return sessions_projection.assemble_sessions(
                filtered_rows, aurora_res["profile_totals"], limit, offset, [], {},
            )

    targets = ([_cron_profile_home(profile)] if profile and profile != "all"
               else _profile_targets("GET /api/profiles/sessions"))

    # Source scoping (see /api/sessions): recents pass exclude_sources=cron, the cron-jobs
    # section source=cron — two independent lists so cron sessions can't starve recents.
    filters = dict(
        source=source or None, sources=_csv_list(sources) or None,
        exclude_sources=_csv_list(exclude_sources) or None, min_message_count=max(0, min_messages),
        include_archived=archived == "include", archived_only=archived == "only")
    # Over-fetch per profile so the merged+sorted window is correct for the requested page.
    # ``limit`` is already bounded to 500 by FastAPI; the offset is caller-controlled
    # pagination state, so include it instead of capping the source window at 500.
    # Otherwise page 3 of a 577-row profile is permanently empty even though ``total``
    # reports the remaining rows.
    per_profile = limit + offset

    merged: list[dict[str, Any]] = []
    totals: dict[str, int] = {}
    errors: list[dict[str, str]] = []
    now = time.time()
    for name, home in targets:
        include_subagents, exclude = (subagent_listing_scope(
            home, source=source or None, sources=_csv_list(sources) or None,
            exclude_sources=_csv_list(exclude_sources) or None)
            if home is not None else (False, filters["exclude_sources"]))
        scoped = {**filters, "exclude_sources": exclude, "include_subagents": include_subagents}
        # The policy is read here, not in the cached read: it lives in config.yaml, which changes
        # without moving state.db's data_version, so it has to be part of the key.
        policy = automated_session_sources(home) if automated == "exclude" and home is not None else None
        cache_key = (per_profile, order, full, automated_policy_key(policy) if policy is not None else None, tuple(
            (key, tuple(value) if isinstance(value, list) else value) for key, value in scoped.items()))

        def _read(db, scoped=scoped, home=home, policy=policy):
            if policy is not None:
                skip, automated_sources, excluded_pairs = automated_listing_exclusion(home, db, policy)
                if skip:
                    return [], 0
                scoped = {**scoped, "exclude_sources": sorted(
                    {*(scoped["exclude_sources"] or []), *automated_sources}) or None}
                if excluded_pairs:
                    scoped["exclude_source_pairs"] = excluded_pairs
            rows = db.list_sessions_rich(
                limit=per_profile, offset=0, order_by_last_active=order == "recent",
                # Same SQL-level blob skip as /api/sessions.
                compact_rows=not full, include_pinned=True, **scoped)
            return rows, db.session_count(exclude_children=True, **scoped)

        result = _read_serial_profile_db(name, home, errors, _read, cache_key)
        if result:
            rows, totals[name] = result
            merged.extend(stamp_automated(_tag_rows(rows, name, now), home))

    window = sessions_projection.select_list_window(merged, limit, offset, order, archived, full)
    annotate_kanban_activity(window, display=True)
    annotate_goal_activity(window)
    annotate_cron_activity(window)
    annotate_background_activity(window)
    annotate_turn_activity(window)
    annotate_subagent_activity(window)
    annotate_review_wait(window)
    return sessions_projection.assemble_sessions(
        window, totals, limit, offset, errors, _corrupt_profile_stores(targets))


# [daveey] Row columns a stamp answer carries besides the annotators' own keys: the project placement (cwd/git) and
# the stored outcome, which a replica record also lacks.
_SESSION_STAMP_COLUMNS = sessions_projection.SESSION_STAMP_COLUMNS


# Admit scan contenders on the event loop, before they consume AnyIO slots.
# Keep the synchronous entry point and cross-loop DB lock for direct callers.
# The body is JSON-encoded once per coalesced read, in the worker thread: FastAPI's
# jsonable_encoder walk of a 200-row page on the loop was most of this route's CPU. [daveey]
_profiles_sessions_admitted = coalesced_read(
    encoded_in_thread(get_profiles_sessions), thread_runner=lane_runner("sessions"))


@functools.wraps(_profiles_sessions_admitted)
async def _profiles_sessions_http(*args, **kwargs):
    # Joined requests share the rendered body; each sends its own Response object.
    return per_request_response(await _profiles_sessions_admitted(*args, **kwargs))


_SESSION_FACT_ROUTES = ScopedSessionsRoutes()


def bind_sessions_facts(handle, scope):
    """Create a scoped binding; authorized middleware selects it with use(binding)."""
    return _SESSION_FACT_ROUTES.install(handle, scope)


_profiles_sessions_http = _SESSION_FACT_ROUTES.wrap("sessions", _profiles_sessions_http)
sessions_router.add_api_route("/api/profiles/sessions", _profiles_sessions_http, methods=["GET"])


def get_profiles_session_stamps(ids: str = Query(..., max_length=8000), profile: str = "default"):
    """[daveey] Activity stamps (kanban_*, goal/cron/background/turn/review, outcome, cwd) of the named sessions of
    one profile, read the way the list endpoints annotate their rows. The Desktop sidebar shows another gateway's
    older chats from the hub replica, whose records carry none of these; the projects tree carries only a few
    previews per project, so a replica row outside it painted no waiting/stuck stripe. Missing ids are omitted."""
    from hermes_state_outcome import stamp_outcome_rows

    wanted = list(dict.fromkeys(s.strip() for s in ids.split(",") if s.strip()))[:100]
    from hermes_cli import aurora_sessions

    if aurora_sessions.is_aurora_sessions_enabled():
        scope_prof = (profile or "default").strip() or "default"
        try:
            batch = aurora_sessions.get_sessions_batch(
                wanted, profile_name=scope_prof, include_lineage=True
            )
            rows = [batch[sid] for sid in wanted if sid in batch]
        except aurora_sessions.AuroraSessionsError as exc:
            if aurora_sessions.is_aurora_primary_enabled():
                raise HTTPException(status_code=503, detail=str(exc)) from exc
            _log.warning("GET /api/profiles/sessions/stamps Aurora failed, falling back to SQLite: %s", exc)
        else:
            profile_homes = {name: home for name, home in _profile_targets("GET /api/profiles/sessions/stamps")}
            _stamp_aurora_rows(rows, profile_homes, {})
            base = [set(row) for row in rows]
            annotate_subagent_activity(rows)
            annotate_review_wait(annotate_turn_activity(annotate_background_activity(annotate_cron_activity(
                annotate_goal_activity(annotate_kanban_activity(rows, display=True))))))
            return sessions_projection.assemble_stamps(rows, base, scope_prof)
    name, home = _cron_profile_home(profile or "default")
    now = time.time()

    def _read(db) -> list[dict[str, Any]]:
        found = []
        for sid in wanted:
            row = db.get_session(sid)
            if row:
                row["_lineage_ids"] = db.get_compression_chain(sid)
                found.append(row)
        return found

    rows = _read_profile_db(name, home, None, _read) or []
    stamp_outcome_rows(_tag_rows(rows, name, now))
    stamp_automated(rows, home)
    base = [set(row) for row in rows]
    annotate_subagent_activity(rows)
    annotate_review_wait(annotate_turn_activity(annotate_background_activity(annotate_cron_activity(
        annotate_goal_activity(annotate_kanban_activity(rows, display=True))))))
    return sessions_projection.assemble_stamps(rows, base, name)


async def _session_stamps_legacy(**kwargs):
    return await run_in_threadpool(get_profiles_session_stamps, **kwargs)


sessions_router.add_api_route(
    "/api/profiles/sessions/stamps",
    _SESSION_FACT_ROUTES.wrap("sessions_stamps", _session_stamps_legacy,
                              signature=inspect.signature(get_profiles_session_stamps)),
    methods=["GET"])


@_sidebar_singleflight_cache
@_display_carry.offers("sessions_sidebar")
@_la.accounted("route/profiles.sessions.sidebar")
def get_profiles_sessions_sidebar(
    recents_profile: str = "all", recents_limit: int = 20, recents_exclude: str | None = None,
    cron_limit: int = 50, messaging_limit: int = 100, messaging_exclude: str | None = None,
    list_slices: bool = False):
    """Batched sidebar session slices (recents / cron / messaging) — one profile-DB open per
    refresh instead of three ``/api/profiles/sessions`` calls. Same row projection and 300s
    active heuristic as the per-slice endpoint; all slices use ``min_messages=1`` /
    ``archived=exclude`` / recency order.

    ``recents_profile`` scopes the WHOLE payload, not just recents — the sidebar has one
    scope, so a concrete profile must never show another profile's Telegram threads or
    cronjobs; ``all`` asks for everything.

    See #42651, #65710, #70629.
    """
    if list_slices:
        from hermes_cli.profile_session_list_slices import read_list_slices
        return read_list_slices(
            get_profiles_sessions, one_annotation_snapshot, profile=recents_profile,
            recents_limit=min(max(recents_limit, 1), 500), cron_limit=min(max(cron_limit, 1), 500),
            messaging_limit=min(max(messaging_limit, 1), 500),
            recents_exclude=recents_exclude, messaging_exclude=messaging_exclude)
    from hermes_cli import aurora_sessions

    if aurora_sessions.is_aurora_sessions_enabled():
        recents_scope = (recents_profile or "all").strip() or "all"
        prof_filter = None if recents_scope == "all" else recents_scope
        recents_exclude_list = _csv_list(recents_exclude)
        messaging_exclude_list = _csv_list(messaging_exclude)
        cap = {
            "recents": min(max(recents_limit, 1), 500),
            "cron": min(max(cron_limit, 1), 500),
            "messaging": min(max(messaging_limit, 1), 500),
        }
        profile_homes = {name: home for name, home in _profile_targets("GET /api/profiles/sessions/sidebar")}
        auto_cache: dict[str, Any] = {}
        try:
            recents_rows, prof_totals_rec = _fetch_aurora_sidebar_recents(
                aurora_sessions,
                recents_scope=recents_scope,
                prof_filter=prof_filter,
                limit=cap["recents"],
                profile_homes=profile_homes,
                recents_exclude_list=recents_exclude_list,
                auto_cache=auto_cache,
            )
            cron_res = aurora_sessions.list_sessions(
                profile_name=prof_filter, archived="exclude", order="recent",
                limit=cap["cron"], min_messages=1, source="cron",
                include_children=False, include_subagents=False,
            )
            msg_res = aurora_sessions.list_sessions(
                profile_name=prof_filter, archived="exclude", order="recent",
                limit=cap["messaging"], min_messages=1,
                sources=list(MESSAGING_SIDEBAR_SOURCES), exclude_sources=messaging_exclude_list or None,
                include_children=False, include_subagents=False,
            )
            usage_res = aurora_sessions.get_usage_totals(profile_name=prof_filter, min_messages=1, include_archived=False)
        except aurora_sessions.AuroraSessionsError as exc:
            if aurora_sessions.is_aurora_primary_enabled():
                raise HTTPException(status_code=503, detail=str(exc)) from exc
            _log.warning("GET /api/profiles/sessions/sidebar Aurora failed, falling back to SQLite: %s", exc)
        else:
            def _window_aurora(win: list[dict[str, Any]]) -> list[dict[str, Any]]:
                annotate_subagent_activity(win)
                return annotate_review_wait(annotate_turn_activity(annotate_background_activity(annotate_cron_activity(
                    annotate_goal_activity(annotate_kanban_activity(win, display=True))))))

            slice_rows = {
                "recents": _stamp_aurora_rows(recents_rows, profile_homes, auto_cache),
                "cron": _stamp_aurora_rows(cron_res["sessions"], profile_homes, auto_cache),
                "messaging": _stamp_aurora_rows(msg_res["sessions"], profile_homes, auto_cache),
            }
            from hermes_cli import kanban_activity_identity, kanban_external_activity

            with one_annotation_snapshot():
                selected = {
                    key: sessions_projection.select_sidebar_window(slice_rows[key], cap[key])
                    for key in sessions_projection.SIDEBAR_SLICES
                }
                kanban_external_activity.declare_sessions(
                    sid for win in selected.values() for row in win for sid in kanban_activity_identity.row_ids(row)
                )
                windows = {key: _window_aurora(win) for key, win in selected.items()}
            scanned_names = sorted(prof_totals_rec.keys()) or ([recents_scope] if recents_scope != "all" else ["default"])
            recents_truncated = {name: int(prof_totals_rec.get(name, 0)) > cap["recents"] for name in scanned_names}
            profile_usage = usage_res.get("by_profile") or {}
            return sessions_projection.assemble_sidebar(
                windows,
                recents_scope=recents_scope,
                errors=[],
                retryable=[],
                storage={},
                scanned=scanned_names,
                contributed=set(scanned_names),
                truncated=recents_truncated,
                usage=profile_usage,
                messaging_total=int(msg_res.get("total") or len(msg_res["sessions"])),
            )
    targets = _profile_targets("GET /api/profiles/sessions/sidebar")

    recents_scope = (recents_profile or "all").strip() or "all"
    recents_exclude_list = _csv_list(recents_exclude)
    messaging_exclude_list = _csv_list(messaging_exclude)
    # (source, sources, exclude) per slice: explicit allowlists keep synthetic probes, test
    # harnesses, and ad-hoc ``--source <label>`` runs out of recents and messaging even when
    # a profile has not configured ``sessions.interactive_sources``; ``source=cron`` is cron.
    slice_scope = {
        "recents": (None, INTERACTIVE_SIDEBAR_SOURCES, recents_exclude_list),
        "cron": ("cron", None, None),
        "messaging": (None, MESSAGING_SIDEBAR_SOURCES, messaging_exclude_list),
    }
    cap = {"recents": min(max(recents_limit, 1), 500), "cron": min(max(cron_limit, 1), 500),
           "messaging": min(max(messaging_limit, 1), 500)}
    rows: dict[str, list[dict[str, Any]]] = {k: [] for k in slice_scope}
    recents_truncated: dict[str, bool] = {}
    profile_totals: dict[str, dict[str, float]] = {}
    errors: list[dict[str, str]] = []
    now = time.time()

    def _slice(db, key, recents_subagents=(False, None), recents_sources=None):
        source, sources, exclude = slice_scope[key]
        # Only recents takes subagent runs (sessions.show_subagents); cron/messaging keep shape.
        include_subagents, exclude = recents_subagents if key == "recents" else (False, exclude)
        if key == "recents" and recents_sources is not None:
            sources = recents_sources
        # include_pinned: a pinned conversation must reach the sidebar even when it has aged
        # past the window, or its Pinned row renders empty.
        return db.list_sessions_rich(
            source=source, sources=list(sources) if sources is not None else None,
            exclude_sources=exclude or None, limit=cap[key], offset=0,
            min_message_count=1, include_archived=False, archived_only=False,
            order_by_last_active=True, compact_rows=True, include_pinned=True,
            include_subagents=include_subagents)

    def _build_slices(db, cache_key, recents_subagents, recents_sources):
        # ``usage`` is aggregated in SQL rather than over the recents window: the window is a
        # page, and a total that shrank when you scrolled would be worse than no total at all.
        slices = {"recents": _slice(db, "recents", recents_subagents, recents_sources), "usage": db.usage_totals(),
                  "cron": _slice(db, "cron"), "messaging": _slice(db, "messaging")}
        _sidebar_profile_cache_put(cache_key, slices)
        return slices

    scanned = []
    contributed: set = set()
    for name, home in targets:
        if recents_scope != "all" and name != recents_scope:
            continue
        scanned.append((name, home))
        db_path = _profile_state_db(home)
        if not db_path.exists():
            continue
        automated = automated_session_sources(home)
        recents_subagents = subagent_listing_scope(home, exclude_sources=recents_exclude_list or None)
        recents_sources = tuple(sidebar_recents_sources(automated, include_subagents=recents_subagents[0]))
        profile_cache_key = (str(db_path), _sidebar_db_fingerprint(db_path), cap["recents"],
                             tuple(recents_exclude_list), cap["cron"], cap["messaging"],
                             tuple(messaging_exclude_list), recents_subagents[0], recents_sources)
        slices = _sidebar_profile_cache_get(profile_cache_key)
        if slices is None:
            slices = _read_profile_db(
                name, home, errors,
                lambda db: _build_slices(db, profile_cache_key, recents_subagents, recents_sources))
            if slices is None:
                continue
        if _slice_has_rows(slices):
            contributed.add(name)
        # A full window means more rows remain on disk — all "load more" needs, at no cost
        # beyond the rows already read. Pinned rows count: they occupy LIMIT slots, and a
        # short list has nothing past the page for the pin back-fill to add, so pins cannot
        # fake a full page (#81484).
        recents_truncated[name] = len(slices["recents"]) >= cap["recents"]
        profile_totals[name] = slices["usage"]
        for key in slice_scope:
            rows[key].extend(stamp_automated(
                _tag_rows(slices[key], name, now), automated_sources=automated))

    def _window(win: list[dict[str, Any]]) -> list[dict[str, Any]]:
        annotate_subagent_activity(win)
        return annotate_review_wait(annotate_turn_activity(annotate_background_activity(annotate_cron_activity(
            annotate_goal_activity(annotate_kanban_activity(win, display=True))))))

    storage = _corrupt_profile_stores(scanned)
    retryable = _retryable_profile_errors(errors, scanned)
    scanned_names = [name for name, _home in scanned]
    windows = {}
    if not sessions_projection.sidebar_failed(
            recents_scope, retryable, storage, scanned_names, contributed):
        from hermes_cli import kanban_activity_identity, kanban_external_activity

        with one_annotation_snapshot():
            selected = {key: sessions_projection.select_sidebar_window(rows[key], cap[key])
                        for key in sessions_projection.SIDEBAR_SLICES}
            # [daveey] The slices' one board read need cover only these sessions (t_01a21ab4eb964866).
            kanban_external_activity.declare_sessions(
                sid for win in selected.values() for row in win for sid in kanban_activity_identity.row_ids(row))
            windows = {key: _window(win) for key, win in selected.items()}
    return sessions_projection.assemble_sidebar(
        windows, recents_scope=recents_scope, errors=errors, retryable=retryable,
        storage=storage, scanned=scanned_names, contributed=contributed,
        truncated=recents_truncated, usage=profile_totals, messaging_total=len(rows["messaging"]))


def _merge_by_id(into: dict[str, dict[str, Any]], entries: list[dict[str, Any]], child_key: str) -> None:
    """Fold ``entries`` into ``into`` by id, recursing through one child list (repos merge
    their lanes, lanes merge their sessions). Counts add up; everything else is
    first-writer, since the entries describe the same path either way."""
    for entry in entries:
        existing = into.get(entry["id"])
        if existing is None:
            into[entry["id"]] = entry
            continue
        if child_key == "sessions":
            existing["sessions"].extend(entry.get("sessions") or [])
        else:
            children: dict[str, dict[str, Any]] = {c["id"]: c for c in existing.get(child_key) or []}
            _merge_by_id(children, entry.get(child_key) or [], "sessions")
            existing[child_key] = list(children.values())
        if "sessionCount" in existing:
            existing["sessionCount"] = (existing.get("sessionCount") or 0) + (entry.get("sessionCount") or 0)


def _merge_profile_tree(
    merged: dict[str, dict[str, Any]], projects: list[dict[str, Any]], profile: str,
    preview_limit: int) -> None:
    """Fold one profile's projects into the shared tree, keyed by folder: the same checkout
    in two profiles is one group, as is ``__no_project__`` (else one "Home" per profile), and
    a declared project (``p_<hash>``) folds with another profile's auto entry for the same
    folder. Sessions carry the owning profile; a group header never claims a single owner."""
    for project in projects:
        project["sessionMembership"] = project.get("sessionMembership", [
            {"id": sid, "profile": profile} for sid in project.get("sessionIds") or []])
        lane_sessions = (s for r in project.get("repos") or []
                         for lane in r.get("groups") or []
                         for s in lane.get("sessions") or [])
        for session in [*lane_sessions, *(project.get("previewSessions") or [])]:
            session["profile"] = profile
            session["is_default_profile"] = profile == "default"

        # Same folder-identity notion the per-profile tree builder uses (``_path_key``):
        # shape-derived — Windows paths case-fold on any host, separators unify, NFC —
        # so the cross-profile merge agrees by construction with the trees it merges.
        from tui_gateway.project_tree import _path_key
        key = _path_key(project.get("path") or project["id"])
        # A per-profile read is merged again by its caller, which cannot compute this key.
        project["mergeKey"] = key
        existing = merged.get(key)
        if existing is None:
            merged[key] = project
            continue

        # A declared project carries the label, color and icon the user chose, so it wins
        # the identity when it meets another profile's auto entry.
        if existing.get("isAuto") and not project.get("isAuto"):
            existing, project = project, existing
            merged[key] = existing

        existing["sessionMembership"].extend(project["sessionMembership"])
        existing["sessionIds"] = list(dict.fromkeys((existing.get("sessionIds") or []) + (project.get("sessionIds") or [])))
        repos: dict[str, dict[str, Any]] = {r["id"]: r for r in existing.get("repos") or []}
        _merge_by_id(repos, project.get("repos") or [], "groups")
        existing["repos"] = list(repos.values())
        for total_key in ("sessionCount", "totalTokens", "totalCostUsd"):
            existing[total_key] = (existing.get(total_key) or 0) + (project.get(total_key) or 0)
        existing["lastActive"] = max(existing.get("lastActive") or 0, project.get("lastActive") or 0)
        previews = (existing.get("previewSessions") or []) + (project.get("previewSessions") or [])
        previews.sort(key=_recency, reverse=True)
        existing["previewSessions"] = previews[:preview_limit]


def profile_project_trees(
    preview_limit: int = 3, session_limit: int = 2000, errors: Optional[list[dict[str, str]]] = None, *,
    log_label: str = "profile project trees", profile: Optional[str] = None,
) -> list[tuple[str, Optional[dict[str, Any]]]]:
    """``(profile, tree)`` for every profile (or only ``profile``, see ``_scoped_profile_targets``):
    each profile's own, unmerged ``build_tree`` result (``hydrate=False``, discovery off, so
    read-only). ``tree`` is None when the profile's state.db could not be read; a profile with no
    state.db yet has an empty tree. [daveey]"""
    from tui_gateway import server as gateway_server
    out: list[tuple[str, Optional[dict[str, Any]]]] = []
    for name, home in _scoped_profile_targets(log_label, profile):
        failed: list[dict[str, str]] = []
        tree = _profile_project_tree(gateway_server, name, home, failed, preview_limit, session_limit)
        if errors is not None:
            errors.extend(failed)
        out.append((name, None if failed else (tree or {"projects": [], "scoped_session_ids": []})))
    return out


def _profile_project_tree(gateway_server, name, home, failed, preview_limit, session_limit):
    """One profile's tree. Its session rows are a pure projection of its state.db (and config, in the key), so they
    are kept until that store commits [daveey]: on the hub 12 of 13 stores are idle between the Desktop's tree
    refreshes, yet every response re-ranked and re-projected each one (~2,000 rows, t_01a21ab4eb964866). The
    activity annotation and the build run on every response; only the store read is reused."""
    with _hermes_home_scope(home):
        key = gateway_server.project_tree_rows_key(session_limit)

    def scan():
        def read(db):
            with _hermes_home_scope(home):
                return gateway_server.project_tree_rows(db, session_limit)
        return _read_profile_db(name, home, failed, read)

    from hermes_cli.aurora_sessions import is_aurora_primary_enabled

    if is_aurora_primary_enabled():
        rows = scan()
    else:
        with _PROJECT_TREE_SCAN_LOCK:
            rows = _PROJECT_TREE_SCAN_CACHE.read(home, key, scan, clone=_clone_tree_rows)
    if rows is None:  # no state.db yet (an empty tree), or the read failed (``failed`` says so)
        return None
    try:
        with _hermes_home_scope(home):
            tree, _active_id = gateway_server._build_project_tree(
                None, preview_limit=preview_limit, hydrate=False,
                session_limit=session_limit, include_discovered=False, rows=rows)
        return tree
    except Exception as exc:  # health: allow BLE001 -- _read_profile_db's boundary: a broken profile drops out alone
        _log.debug("project tree build failed for profile %s", name, exc_info=True)
        _warn_profile_read_error(name, exc)
        failed.append({"profile": name, "error": str(exc)})
        return None


from hermes_cli import projects_fact_routes


@projects_fact_routes.route
@_sidebar_singleflight_cache
@projects_fact_routes.legacy_reader
@_la.accounted("route/profiles.projects.tree")
def get_profiles_projects_tree(preview_limit: int = 3, session_limit: int = 2000, profile: Optional[str] = None):
    """Project tree for every profile at once, for the all-profiles sidebar.

    ``projects.tree`` over JSON-RPC answers for the backend's own profile only; this runs the
    same builder once per profile against its ``state.db``, scoping the other inputs
    (projects.db, repo-scan policy, junk filters) through the home override. Discovery is
    off: a repo with zero sessions is the same repo in every profile (the disk scan would
    multiply empty lanes by the profile count), and discovery is the one part of the builder
    that writes (policy reconciliation), which a read-only fan-out must not do.

    ``profile`` limits the scan to that one profile: a native grant may read only its own, so
    the Desktop merges one such read per profile by each project's ``mergeKey``.
    """
    merged: dict[str, dict[str, Any]] = {}
    scoped_session_ids: list[str] = []
    errors: list[dict[str, str]] = []

    from hermes_cli.goal_session_activity import one_goal_read
    from hermes_cli.kanban_external_activity import one_board_read

    # One read of each (root-pinned) board's external state, and of every store's goals, for every profile's
    # annotation in this response.
    with one_board_read(), one_goal_read():
        trees = profile_project_trees(
            preview_limit, session_limit, errors, log_label="GET /api/profiles/projects/tree", profile=profile)
    for name, tree in trees:
        if tree is not None:
            _merge_profile_tree(merged, tree["projects"], name, preview_limit)
            scoped_session_ids.extend(tree["scoped_session_ids"])

    # active_id is None: ownership is per profile, so no project is "the active one" here.
    projects = sorted(merged.values(), key=lambda p: p.get("lastActive") or 0, reverse=True)
    return {"projects": projects, "active_id": None, "scoped_session_ids": scoped_session_ids,
            "errors": errors}


sessions_router.add_api_route(
    "/api/profiles/sessions/sidebar",
    _SESSION_FACT_ROUTES.wrap("sessions_sidebar", get_profiles_sessions_sidebar.http_endpoint), methods=["GET"])
sessions_router.add_api_route(
    "/api/profiles/projects/tree", get_profiles_projects_tree.http_endpoint, methods=["GET"])


# `gh pr create` prints the PR url and nothing else, so a tool result whose whole output IS a
# PR url means this session opened that PR; a url inside prose is a session TALKING about one.
_PR_URL_RE = re.compile(r"^https://github\.com/[\w.-]+/[\w.-]+/pull/(\d+)/?$")


def _pr_url_from_tool_output(content: str) -> Optional[tuple[int, str]]:
    """The (number, url) a tool result announces, or None."""
    try:
        output = (json.loads(content) or {}).get("output")
    except (json.JSONDecodeError, TypeError, AttributeError):
        return None
    if not isinstance(output, str):
        return None
    match = _PR_URL_RE.match(output.strip())
    return (int(match.group(1)), match.group(0)) if match else None


@sessions_router.post("/api/profiles/sessions/pull-requests")
def post_profiles_sessions_pull_requests(body: SessionPrScanBody, profile: Optional[str] = None):
    """The PR each of these sessions opened, recovered from its own transcript: a session
    that starts in the main checkout and works in a worktree has no branch of its own, so
    its PR is invisible to the branch join — but ``gh pr create`` ran in the conversation
    (see ``_pr_url_from_tool_output``). Read-only across every profile."""
    wanted = list(dict.fromkeys(s for s in (body.ids or []) if s))[:2000]
    if not wanted:
        return {"pull_requests": {}, "scanned": []}

    found: dict[str, dict[str, Any]] = {}

    def _read(db):
        for pr in db.find_pr_url_messages(wanted):
            parsed = _pr_url_from_tool_output(pr["content"])
            if parsed:
                # Oldest-first, so a later `gh pr create` (the replacement PR) wins.
                found[pr["session_id"]] = {"number": parsed[0], "url": parsed[1]}

    for name, home in _scoped_profile_targets("POST /api/profiles/sessions/pull-requests", profile):
        _read_profile_db(name, home, None, _read)

    # ``scanned``: every id looked at, so the caller can remember "nothing there".
    return {"pull_requests": found, "scanned": wanted}


@functools.partial(coalesced_read, thread_runner=lambda func: run_in_threadpool(func))
def _read_profiles():
    from hermes_cli import profiles as profiles_mod
    try:
        # Polled by the Desktop on every focus/roster tick: never walk skill trees in-request.
        profiles = [_profile_to_dict(p) for p in profiles_mod.list_profiles(lazy_skill_count=True)]
    except Exception:
        _log.exception("GET /api/profiles failed; falling back to profile directory scan")
        profiles = _fallback_profile_dicts(profiles_mod)
    return {"profiles": scope_to_launch_profile(profiles, lambda row: row.get("name"))}


@router.get("/api/profiles")
async def list_profiles_endpoint():
    return await _read_profiles()


@router.post("/api/profiles")
async def create_profile_endpoint(body: ProfileCreate):
    explicit_source = (body.clone_from or "").strip()
    if explicit_source:
        # Clone config/skills/SOUL (or full state when clone_all) from the named source.
        clone_from, clone_config = explicit_source, not body.clone_all
    elif body.clone_all:
        # Historical dashboard behavior: clone-all with no explicit source copies default.
        clone_from, clone_config = "default", False
    else:
        clone_from = "default" if body.clone_from_default else None
        clone_config = body.clone_from_default
    from hermes_cli.profile_provision import CREATE_REFUSALS, ProfileCreateRequest, provision_profile
    provider = (body.provider or "").strip()
    model = (body.model or "").strip()
    request = ProfileCreateRequest(
        name=body.name, clone_from=clone_from, clone_all=body.clone_all, clone_config=clone_config,
        no_skills=body.no_skills, description=body.description, clone_channels=body.clone_channels,
        soul=body.soul,
        model=model, provider=provider, model_validate_in=get_process_hermes_home(),
        mcp_servers=tuple(body.mcp_servers), keep_skills=tuple(body.keep_skills),
        mirror_credentials=body.mirror_credentials, share_auth=body.share_auth)
    with _profile_errors("POST /api/profiles failed", not_found=(),
                         bad_request=CREATE_REFUSALS):
        # Off the loop: creation asks a live multiplexer to serve the profile now over its control
        # socket, and on the gateway's own listener (the Webapp) that socket answers on this loop.
        result = await asyncio.to_thread(provision_profile, request)
    path = result.path

    # Hub installs spawn async, scoped via `-p <name>` (a fresh subprocess re-binds
    # skills_hub.SKILLS_DIR at import). PIDs go back for the UI to poll.
    def _spawn_install(ident: str):
        return _spawn_hermes_action(["-p", body.name, "skills", "install", ident, "--yes"],
                                    _hub_action_name("install", ident)).pid

    hub_installs: list[dict[str, Any]] = [
        {"identifier": ident, "pid": _best_effort(
            "Spawning hub-skill install %s for new profile %s failed", ident, body.name,
            fn=lambda: _spawn_install(ident))}
        for ident in ((i or "").strip() for i in body.hub_skills) if ident]

    return {"ok": True, "name": body.name, "path": str(path), "model_set": result.model_set,
            "model_error": result.model_error, "mcp_written": result.mcp_written,
            "skills_disabled": result.skills_disabled, "hub_installs": hub_installs,
            "soul_set": body.soul is not None, "warnings": result.warnings}


@router.get("/api/profiles/active")
async def get_active_profile_endpoint():
    """``active`` is the sticky default written by ``hermes profile use`` (what new CLI
    invocations pick up); ``current`` is the profile this running dashboard is scoped to."""
    from hermes_cli import profiles as profiles_mod

    def _run():
        # Both reads touch the filesystem; one hop so sidebar polling costs one round-trip.
        def _or_default(fn, on_error="default"):
            try:
                return fn() or "default"
            except Exception:
                return on_error
        # A dashboard that cannot name its own home must not read as the machine
        # dashboard: "default" is exactly what lets the SPA adopt the sticky profile.
        return {"active": _or_default(profiles_mod.get_active_profile),
                "current": _or_default(profiles_mod.get_active_profile_name, on_error="custom")}

    return await run_in_threadpool(_run)


@router.post("/api/profiles/active")
async def set_active_profile_endpoint(body: ProfileActiveUpdate):
    """Set the sticky active profile (mirrors ``hermes profile use``); does not retarget the
    running dashboard, only subsequent CLI commands and gateways."""
    from hermes_cli import profiles as profiles_mod
    with _profile_errors("POST /api/profiles/active failed"):
        # Stats the target, creates the state directory, writes via temp file + replace.
        await run_in_threadpool(profiles_mod.set_active_profile, body.name)
    return {"ok": True, "active": profiles_mod.normalize_profile_name(body.name)}


@router.get("/api/profiles/{name}/setup-command")
async def get_profile_setup_command(name: str):
    return {"command": _profile_setup_command(name)}


# (executable, flag): None = takes one quoted `sh -lc '…'` string after -e; "" = argv follows
# the executable directly (kitty).
_LINUX_TERMINALS = (
    ("x-terminal-emulator", "-e"), ("gnome-terminal", "--"), ("konsole", "-e"),
    ("xfce4-terminal", None), ("mate-terminal", None), ("lxterminal", None),
    ("tilix", "-e"), ("alacritty", "-e"), ("kitty", ""), ("xterm", "-e"))


def _linux_terminal_commands(command: str) -> list:
    sh = ["sh", "-lc", command]
    quoted = f"sh -lc '{command}'"
    return [
        (exe, [exe, "-e", quoted] if flag is None else [exe, *([flag] if flag else []), *sh])
        for exe, flag in _LINUX_TERMINALS]


@router.post("/api/profiles/{name}/open-terminal")
async def open_profile_terminal_endpoint(name: str):
    with _profile_errors("POST /api/profiles/%s/open-terminal failed", name):
        command = _profile_setup_command(name)

        if sys.platform.startswith("win"):
            subprocess.Popen(["cmd.exe", "/c", "start", "", command])  # noqa: ASYNC220 -- fire-and-forget spawn; Popen returns immediately and callers need the Popen object
        elif sys.platform == "darwin":
            escaped = command.replace("\\", "\\\\").replace('"', '\\"')
            subprocess.Popen(["osascript", "-e",  # noqa: ASYNC220 -- fire-and-forget spawn; Popen returns immediately and callers need the Popen object
                              f'tell application "Terminal"\nactivate\ndo script "{escaped}"\nend tell'])
        else:
            for executable, popen_args in _linux_terminal_commands(command):
                if await asyncio.to_thread(subprocess.call, ["which", executable], stdout=subprocess.DEVNULL,
                                           stderr=subprocess.DEVNULL) == 0:
                    subprocess.Popen(popen_args)  # noqa: ASYNC220 -- fire-and-forget spawn; Popen returns immediately and callers need the Popen object
                    break
            else:
                raise HTTPException(status_code=400, detail="No supported terminal emulator found")
    return {"ok": True, "command": command}


@router.patch("/api/profiles/{name}")
async def rename_profile_endpoint(name: str, body: ProfileRename):
    from hermes_cli import profiles as profiles_mod
    with _profile_errors("PATCH /api/profiles/%s failed", name,
                         bad_request=(ValueError, FileExistsError)):
        # Stops a running gateway (10 s poll), renames the directory, lets the profile's memory
        # provider re-key its state and regenerates the wrapper script.
        path = await run_in_threadpool(profiles_mod.rename_profile, name, body.new_name)
    # For the default profile the rename lands as a presentation-only display_name; the
    # canonical id ("default") is always returned so callers keying on `name` stay correct.
    try:
        is_default = profiles_mod.normalize_profile_name(name) == "default"
    except ValueError:
        is_default = False
    if is_default:
        return {"ok": True, "name": "default", "display_name": body.new_name.strip(), "path": str(path)}
    return {"ok": True, "name": profiles_mod.normalize_profile_name(body.new_name), "path": str(path)}


@router.delete("/api/profiles/{name}")
async def delete_profile_endpoint(name: str):
    """The dashboard collects the user's confirmation in its own dialog, so ``yes=True``
    always skips the CLI's interactive prompt.

    A delete whose identity settlement stays pending answers ``ok`` with ``settlement_pending``
    and the retry command: the profile directory is already gone, and folding that state into
    the generic 500 made a dashboard client read a completed delete as a failure (its retry
    then 404'd)."""
    from hermes_cli import profiles as profiles_mod
    try:
        with _profile_errors("DELETE /api/profiles/%s failed", name):
            # Polls a running gateway's PID for up to 10 s, then rmtree()s the directory; on the
            # loop that parks every request past the desktop's 10 s WebSocket ready-probe.
            path = await run_in_threadpool(profiles_mod.delete_profile, name, yes=True)
    except ProfileIdentitySettlementPending as exc:
        return {"ok": True, "path": str(exc.path), "identity_settled": False,
                "settlement_pending": True, "retry_command": exc.retry_command}
    return {"ok": True, "path": str(path)}


@router.get("/api/profiles/{name}/soul")
async def get_profile_soul(name: str):
    soul_path = _resolve_profile_dir(name) / "SOUL.md"
    def _run():
        # Probe and read in one hop (two round-trips would widen the check/read window).
        if not soul_path.exists():
            return _MISSING
        return soul_path.read_text(encoding="utf-8-sig")

    content = await _read_off_loop(_run, "SOUL.md", OSError)
    if content is _MISSING:
        return {"content": "", "exists": False}
    return {"content": content, "exists": True}


@router.put("/api/profiles/{name}/soul")
async def update_profile_soul(name: str, body: ProfileSoulUpdate):
    soul_path = _resolve_profile_dir(name) / "SOUL.md"

    def _run():
        from utils import atomic_write_text
        # Atomic: a bare write_text() truncates SOUL.md before the new body lands, and the
        # paired GET reports an unreadable file as "never set" — so an interrupted save would
        # make the editor's next Save persist an empty document. preserve_mode keeps an
        # existing file's mode/owner; create_mode=0o644 covers the first save (profiles
        # chmods only .env to 0600 and SOUL.md is not a secret).
        atomic_write_text(soul_path, body.content, preserve_mode=True, create_mode=0o644)

    try:
        # Temp file + fsync + replace blocks for as long as the filesystem takes to commit.
        await run_in_threadpool(_run)
    except OSError as e:
        _log.exception("PUT /api/profiles/%s/soul failed", name)
        raise HTTPException(status_code=500, detail=f"Could not write SOUL.md: {e}")
    return {"ok": True}


@router.put("/api/profiles/{name}/description")
async def update_profile_description_endpoint(name: str, body: ProfileDescriptionUpdate):
    """Set or clear a profile's role description (kanban routing signal), stored as
    user-authored (``description_auto: false``) so the auto-describer won't overwrite it."""
    from hermes_cli import profiles as profiles_mod
    profile_dir = _resolve_profile_dir(name)
    text = (body.description or "").strip()
    with _profile_errors("PUT /api/profiles/%s/description failed", name,
                         not_found=(), bad_request=()):
        await run_in_threadpool(
            profiles_mod.write_profile_meta, profile_dir, description=text, description_auto=False)
    return {"ok": True, "description": text, "description_auto": False}


@router.put("/api/profiles/{name}/model")
async def update_profile_model_endpoint(name: str, body: ProfileModelUpdate):
    """Set the main model for a specific profile's config.yaml without touching the dashboard's
    own profile — ``POST /api/model/set`` (main scope) via the HERMES_HOME override."""
    profile_dir = _resolve_profile_dir(name)
    provider = (body.provider or "").strip()
    model = (body.model or "").strip()
    if not provider or not model:
        raise HTTPException(status_code=400, detail="provider and model are required")
    from hermes_cli.model_assignment import ModelAssignmentRejected
    with _profile_errors("PUT /api/profiles/%s/model failed", name,
                         not_found=(), bad_request=(ModelAssignmentRejected,)):
        await run_in_threadpool(_write_profile_model, profile_dir, provider, model)
    return {"ok": True, "provider": provider, "model": model}


@router.post("/api/profiles/{name}/describe-auto")
async def describe_profile_auto_endpoint(name: str, body: ProfileDescribeAuto):
    """Auto-generate a profile's description via the auxiliary LLM (mirrors ``hermes profile
    describe <name> --auto``). A failed generation is ``ok: false`` with a reason rather than
    an HTTP error so the UI can surface it inline and let the operator retry."""
    # Resolution stays on the loop: it owns the 400/404 mapping the 500 fallback would flatten.
    _resolve_profile_dir(name)

    def _run():
        from hermes_cli import profile_describer
        return profile_describer.describe_profile(name, overwrite=bool(body.overwrite))

    with _profile_errors("POST /api/profiles/%s/describe-auto failed", name,
                         not_found=(), bad_request=()):
        # A synchronous LLM round-trip with a 60 s ceiling; on the loop it stalls everything.
        outcome = await run_in_threadpool(_run)
    # description_auto mirrors ok: a failed sweep leaves any existing description untouched.
    return {"ok": bool(outcome.ok), "reason": outcome.reason, "description": outcome.description,
            "description_auto": bool(outcome.ok)}


# ── Export / Import ── wraps hermes_cli.profiles.export_profile / import_profile. Paths are
# exchanged, not bytes — the desktop backends share the filesystem with the native dialogs.


def _read_desktop_overlay(profile_dir: Path) -> Any:
    """The desktop appearance overlay bundled with an imported profile
    (``desktop.json`` at the profile root); raises when unreadable."""
    return json.loads((profile_dir / "desktop.json").read_text(encoding="utf-8-sig"))


@router.post("/api/profiles/{name}/export")
async def export_profile_endpoint(name: str, body: ProfileExport):
    from hermes_cli import profiles as profiles_mod
    output = (body.output or "").strip()
    if not output:
        try:
            output = str(profiles_mod.get_profile_export_path(name))
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))
        except OSError as exc:
            raise HTTPException(status_code=500, detail=f"Could not create export directory: {exc}")

    with _profile_errors("POST /api/profiles/%s/export failed", name):
        result = await run_in_threadpool(
            profiles_mod.export_profile, name, output, extra_files=body.extra_files or None)
    return {"ok": True, "archive": str(result)}


@router.post("/api/profiles/import")
async def import_profile_endpoint(body: ProfileImport):
    from hermes_cli import profiles as profiles_mod
    archive = (body.archive or "").strip()
    if not archive:
        raise HTTPException(status_code=400, detail="archive path is required")

    with _profile_errors("POST /api/profiles/import failed",
                         bad_request=(ValueError, FileExistsError)):
        profile_dir = await run_in_threadpool(
            profiles_mod.import_profile, archive, name=(body.name or "").strip() or None)

    imported = profile_dir.name

    # Match the CLI import flow: create the wrapper alias when it's safe.
    _best_effort("Creating wrapper for imported profile %s failed", imported,
                 fn=lambda: (profiles_mod.check_alias_collision(imported)
                             or profiles_mod.create_wrapper_script(imported)))

    # Bundled desktop appearance overlay, so the desktop needn't make another round-trip.
    desktop_overlay = None
    overlay_path = profile_dir / "desktop.json"
    if overlay_path.is_file():
        desktop_overlay = _best_effort(
            "Reading desktop.json from imported profile %s failed", imported,
            fn=lambda: _read_desktop_overlay(profile_dir))
    return {"ok": True, "name": imported, "path": str(profile_dir), "desktop": desktop_overlay}


@router.get("/api/profiles/{name}/desktop-overlay")
async def get_profile_desktop_overlay(name: str):
    """The desktop appearance/interface overlay bundled with an imported profile
    (``desktop.json`` at the profile root), or ``exists: false``."""
    profile_dir = _resolve_profile_dir(name)

    def _run():
        # Probe and read in one hop; _MISSING because desktop.json may hold ``null``.
        if not (profile_dir / "desktop.json").is_file():
            return _MISSING
        return _read_desktop_overlay(profile_dir)

    overlay = await _read_off_loop(_run, "desktop.json", Exception)
    if overlay is _MISSING:
        return {"exists": False, "desktop": None}
    return {"exists": True, "desktop": overlay}
