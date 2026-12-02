"""Aurora Serverless v2 (PostgreSQL 17) + S3 sessions client for Hermes.

Talks to the local ``hermes-control-plane`` API (default ``http://127.0.0.1:8780``)
over a thread-safe keep-alive ``httpx.Client`` pool. Gated by
``HERMES_AURORA_SESSIONS=1`` so rollback to local SQLite is instantaneous.
"""

from __future__ import annotations

import json
import logging
import os
import threading
import time
from contextlib import contextmanager
from datetime import UTC, datetime
from typing import Any, Iterable, Iterator, Optional
from urllib.parse import quote as _url_quote

import httpx

from hermes_cli.aurora_pytest_guard import (
    cp_env_token_candidates as _cp_env_token_candidates,
    is_live_control_plane_url as _is_live_control_plane_url,
    live_cp_refusal_message as _live_cp_refusal_message,
    pytest_live_aurora_blocked as _pytest_live_aurora_blocked,
)

from hermes_cli.aurora_read_cache import (
    SingleFlightTTLCache,
    decode_json_bytes,
    encode_json_bytes,
    poller_reads_active,
)

logger = logging.getLogger(__name__)

DEFAULT_AURORA_CP_URL = "http://127.0.0.1:8780"
_TRUTHY = frozenset({"1", "true", "yes", "on"})
_ACTIVE_WINDOW_S = 300.0
_READ_CACHE_TTL_S = 2.0
_LIST_READ_CACHE = SingleFlightTTLCache(max_entries=128)
_SESSION_READ_CACHE = SingleFlightTTLCache(max_entries=512)


def invalidate_session_cache(session_id: Optional[str] = None) -> None:
    """Evict cached Aurora session reads immediately after a write or client reset."""
    _LIST_READ_CACHE.invalidate()
    if session_id:
        sid = str(session_id)
        _SESSION_READ_CACHE.invalidate(lambda k: isinstance(k, tuple) and len(k) >= 2 and k[1] == sid)
    else:
        _SESSION_READ_CACHE.invalidate()

_LIFECYCLE_PREFIXES = (
    "[kanban]",
    "✔ [",
    "⏸ [",
    "❓ [",
    "[System]",
    "[chat-closeout]",
    "[session-repair]",
    "Canonical user decision",
    "[ASYNC DELEGATION BATCH COMPLETE",
)

_CLIENT_LOCK = threading.Lock()
_SHARED_CLIENT: Optional[httpx.Client] = None
_SHARED_CLIENT_KEY: Optional[tuple[str, str]] = None
_TEST_CLIENT_OVERRIDE: Optional[httpx.Client] = None


class AuroraSessionsError(RuntimeError):
    """Raised when an Aurora control-plane read fails (network, timeout, 5xx)."""


class AuroraRuntimeRefusal(RuntimeError):
    """Typed refusal returned by /v1/sessions/{id}/mutate or /v1/admissions (400/404/409)."""

    def __init__(self, reason: str, *, detail: Optional[str] = None, status_code: int = 409) -> None:
        self.reason = reason
        self.detail = detail
        self.status_code = status_code
        super().__init__(reason)


_SQLITE_SESSION_DB_NAMES = frozenset({
    "state.db", "state.db-wal", "state.db-shm",
    "shared-state.db", "shared-state.db-wal", "shared-state.db-shm",
})


_LOCAL_SQLITE_OVERRIDE = threading.local()


@contextmanager
def local_sqlite_override() -> Iterator[None]:
    """Temporarily bypass HERMES_AURORA_PRIMARY / HERMES_AURORA_SESSIONS on this thread.

    Used by explicit local-store maintenance commands (e.g. ``hermes sessions prune --local-sqlite``)
    so operators can inspect or prune a legacy local ``state.db`` even when Aurora primary mode is
    configured in the environment, without sending write-through mutations to Aurora.
    """
    depth = getattr(_LOCAL_SQLITE_OVERRIDE, "depth", 0)
    _LOCAL_SQLITE_OVERRIDE.depth = depth + 1
    try:
        yield
    finally:
        _LOCAL_SQLITE_OVERRIDE.depth = max(0, depth)


def _is_local_sqlite_override_active() -> bool:
    return getattr(_LOCAL_SQLITE_OVERRIDE, "depth", 0) > 0


def is_aurora_primary_enabled() -> bool:
    """Return True when Postgres/Aurora is the sole primary store (zero SQLite state.db)."""
    if _is_local_sqlite_override_active():
        return False
    return os.environ.get("HERMES_AURORA_PRIMARY", "").strip().lower() in _TRUTHY  # health: allow HX002 -- Aurora primary store cutover flag


def is_sqlite_session_db_path(path: Any) -> bool:
    """Return True when *path* targets a legacy state.db or shared-state.db (or its WAL/SHM sidecar)."""
    if path is None:
        return False
    try:
        raw = os.fspath(path)
    except TypeError:
        raw = str(path)
    if not raw:
        return False
    if raw.startswith("file:"):
        raw = raw[5:].split("?", 1)[0]
    return os.path.basename(raw.rstrip("/\\")) in _SQLITE_SESSION_DB_NAMES


def profile_name_for_state_path(path: Any) -> str:
    """Infer profile name ('default' or named profile) from a state.db path or profile home."""
    try:
        from pathlib import Path
        p = Path(os.fspath(path))
        if p.name in _SQLITE_SESSION_DB_NAMES:
            p = p.parent
        if p.parent.name == "profiles" and p.name:
            return p.name
    except (TypeError, ValueError, OSError):
        logger.debug("Failed to infer profile name from state path %r", path, exc_info=True)
    return "default"


def is_aurora_sessions_enabled() -> bool:
    """Return True when Aurora session reads/write-through (or primary mode) are enabled via env."""
    if _is_local_sqlite_override_active():
        return False
    if is_aurora_primary_enabled():
        return True
    return os.environ.get("HERMES_AURORA_SESSIONS", "").strip().lower() in _TRUTHY  # health: allow HX002 -- Aurora session store write-through/read flag


def aurora_cp_url() -> str:
    """Return the configured control-plane base URL (without trailing slash)."""
    raw = os.environ.get("HERMES_AURORA_CP_URL", "").strip()  # health: allow HX002 -- Aurora control-plane endpoint URL
    return (raw or DEFAULT_AURORA_CP_URL).rstrip("/")


_ENV_TOKEN_CACHE: tuple[str, int, str] | None = None


def _is_loopback_url(url: str) -> bool:
    u = (url or "").lower()
    return (
        u.startswith("http://127.0.0.1")
        or u.startswith("http://localhost")
        or u.startswith("http://[::1]")
        or u.startswith("https://127.0.0.1")
        or u.startswith("https://localhost")
    )


def _read_local_cp_env_token() -> str:
    """Fallback-read HERMES_CP_API_TOKEN / HERMES_AURORA_CP_TOKEN from ~/.hermes/aurora-cp.env
    for local loopback processes (timers, samplers, CLI) whose systemd unit lacks EnvironmentFile."""
    global _ENV_TOKEN_CACHE
    if not _is_loopback_url(aurora_cp_url()):
        return ""
    for path in _cp_env_token_candidates(os.environ.get("HERMES_HOME", "").strip()):
        try:
            st = os.stat(path)
        except OSError:
            continue
        if _ENV_TOKEN_CACHE and _ENV_TOKEN_CACHE[0] == path and _ENV_TOKEN_CACHE[1] == st.st_mtime_ns:
            return _ENV_TOKEN_CACHE[2]
        token = ""
        try:
            with open(path, "r", encoding="utf-8-sig") as fh:
                for line in fh:
                    s = line.strip()
                    if not s or s.startswith("#") or "=" not in s:
                        continue
                    k, v = s.split("=", 1)
                    k = k.strip()
                    if k in ("HERMES_AURORA_CP_TOKEN", "HERMES_CP_API_TOKEN"):
                        val = v.strip().strip('"').strip("'")
                        if val:
                            token = val
                            break
        except OSError:
            continue
        _ENV_TOKEN_CACHE = (path, st.st_mtime_ns, token)
        if token:
            return token
    return ""


def _aurora_cp_token() -> str:
    return (
        os.environ.get("HERMES_AURORA_CP_TOKEN", "").strip()  # health: allow HX002 -- Aurora control-plane auth token
        or os.environ.get("HERMES_CP_API_TOKEN", "").strip()  # health: allow HX002 -- control-plane API auth token alias
        or _read_local_cp_env_token()
    )


def _read_timeout() -> float:
    raw = os.environ.get("HERMES_AURORA_CP_TIMEOUT_S", "").strip()  # health: allow HX002 -- Aurora control-plane read timeout override
    if raw:
        try:
            return max(0.2, float(raw))
        except ValueError:
            pass
    return 5.0


def _write_timeout() -> float:
    raw = os.environ.get("HERMES_AURORA_CP_WRITE_TIMEOUT_S", "").strip()  # health: allow HX002 -- Aurora control-plane write timeout override
    if raw:
        try:
            return max(0.2, float(raw))
        except ValueError:
            pass
    return 2.0


def set_http_client_for_tests(client: Optional[httpx.Client]) -> None:
    """Inject a custom httpx.Client (e.g. MockTransport) in unit tests."""
    global _TEST_CLIENT_OVERRIDE
    with _CLIENT_LOCK:
        _TEST_CLIENT_OVERRIDE = client
    invalidate_session_cache()


def close_client() -> None:
    """Close and clear the shared keep-alive HTTP pool."""
    global _SHARED_CLIENT, _SHARED_CLIENT_KEY
    with _CLIENT_LOCK:
        client, _SHARED_CLIENT, _SHARED_CLIENT_KEY = _SHARED_CLIENT, None, None
    invalidate_session_cache()
    if client is not None:
        try:
            client.close()
        except (httpx.HTTPError, OSError, RuntimeError):
            logger.debug("Error closing Aurora HTTP client", exc_info=True)


def _get_client() -> httpx.Client:
    global _SHARED_CLIENT, _SHARED_CLIENT_KEY
    with _CLIENT_LOCK:
        if _TEST_CLIENT_OVERRIDE is not None:
            return _TEST_CLIENT_OVERRIDE
        base_url = aurora_cp_url()
        if refusal := _live_cp_refusal_message(base_url, include_client_hint=True):
            raise AuroraSessionsError(refusal)
        token = _aurora_cp_token()
        key = (base_url, token)
        if _SHARED_CLIENT is not None and _SHARED_CLIENT_KEY == key and not _SHARED_CLIENT.is_closed:
            return _SHARED_CLIENT
        old = _SHARED_CLIENT
        headers = {"Accept": "application/json"}
        if token:
            headers["Authorization"] = f"Bearer {token}"
        _SHARED_CLIENT = httpx.Client(
            base_url=base_url,
            headers=headers,
            trust_env=False,
            limits=httpx.Limits(
                max_keepalive_connections=20,
                max_connections=50,
                keepalive_expiry=60.0,
            ),
            timeout=httpx.Timeout(connect=1.0, read=_read_timeout(), write=_write_timeout(), pool=2.0),
        )
        _SHARED_CLIENT_KEY = key
    if old is not None:
        try:
            old.close()
        except (httpx.HTTPError, OSError, RuntimeError):
            logger.debug("Error closing replaced Aurora HTTP client", exc_info=True)
    return _SHARED_CLIENT


def _iso_to_epoch(val: Any) -> Optional[float]:
    if val is None or val == "":
        return None
    if isinstance(val, (int, float)) and not isinstance(val, bool):
        ts = float(val)
        return ts / 1000.0 if ts > 1e12 else ts
    if isinstance(val, str):
        raw = val.strip()
        if not raw:
            return None
        try:
            return _iso_to_epoch(float(raw))
        except ValueError:
            pass
        try:
            dt = datetime.fromisoformat(raw)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=UTC)
            return dt.timestamp()
        except ValueError:
            return None
    return None


def _classify_channel(role: str, content: Any, display_kind: Optional[str]) -> str:
    if display_kind == "kanban_notice":
        return "lifecycle"
    if role == "user" and isinstance(content, str) and content.lstrip().startswith(_LIFECYCLE_PREFIXES):
        return "lifecycle"
    return "chat"


def _serialize_content_for_cp(content: Any) -> Optional[str]:
    if content is None:
        return None
    if isinstance(content, str):
        return content
    try:
        import json

        return json.dumps(content, ensure_ascii=False)
    except (TypeError, ValueError):
        return str(content)


def aurora_session_to_desktop_row(
    raw: dict[str, Any], *, now: Optional[float] = None, full: bool = False
) -> dict[str, Any]:
    """Convert a control-plane ``/v1/sessions`` row into Hermes Desktop's exact JSON shape."""
    meta = raw.get("metadata") if isinstance(raw.get("metadata"), dict) else {}
    now_ts = time.time() if now is None else now
    started_ts = _iso_to_epoch(raw.get("started_at")) or 0.0
    last_active = _iso_to_epoch(raw.get("last_activity_at")) or started_ts
    ended_ts = _iso_to_epoch(raw.get("ended_at"))
    last_read_ts = _iso_to_epoch(raw.get("last_read_at"))
    profile_name = str(raw.get("profile_name") or "default")
    mc = meta.get("model_config") if isinstance(meta.get("model_config"), dict) else {}
    billing_provider = raw.get("billing_provider") or meta.get("billing_provider")
    model_provider = (
        raw.get("model_provider")
        or meta.get("model_provider")
        or (mc.get("provider") if isinstance(mc.get("provider"), str) and mc.get("provider") else None)
        or billing_provider
    )
    is_internal_child = bool(
        raw.get("is_internal_child")
        or raw.get("source") == "subagent"
        or meta.get("_delegate_from") is not None
        or mc.get("_delegate_from") is not None
    )

    row: dict[str, Any] = {
        "id": raw["id"],
        "lineage_id": raw.get("lineage_id") or raw["id"],
        "parent_session_id": raw.get("parent_session_id") or meta.get("parent_session_id"),
        "is_internal_child": is_internal_child,
        "_branched_from": meta.get("_branched_from") or mc.get("_branched_from"),
        "_reset_from": meta.get("_reset_from") or mc.get("_reset_from"),
        "source": raw.get("source") or "desktop",
        "created_source": raw.get("created_source") or meta.get("created_source"),
        "user_id": meta.get("user_id"),
        "session_key": meta.get("session_key"),
        "chat_id": meta.get("chat_id"),
        "chat_type": meta.get("chat_type"),
        "thread_id": meta.get("thread_id"),
        "display_name": meta.get("display_name"),
        "profile": profile_name,
        "profile_name": profile_name,
        "is_default_profile": profile_name == "default",
        "title": raw.get("title"),
        "title_source": raw.get("title_source") or meta.get("title_source"),
        "model": raw.get("model"),
        "model_provider": model_provider,
        "billing_provider": billing_provider,
        "cwd": raw.get("cwd"),
        "git_branch": raw.get("git_branch"),
        "git_repo_root": raw.get("git_repo_root") or meta.get("git_repo_root"),
        "started_at": started_ts,
        "ended_at": ended_ts,
        "end_reason": raw.get("end_reason") or meta.get("end_reason"),
        "last_active": last_active,
        "last_activity_at": last_active,
        "last_activity_description": meta.get("last_activity_description"),
        "last_activity_provenance": meta.get("last_activity_provenance"),
        "last_read_at": last_read_ts,
        "is_active": ended_ts is None and (now_ts - last_active) < _ACTIVE_WINDOW_S,
        "archived": bool(raw.get("archived")),
        "auto_archived": bool(meta.get("auto_archived")),
        "pinned": bool(raw.get("pinned")),
        "hidden": bool(raw.get("hidden")),
        "muted": bool(raw.get("muted")),
        "unread": last_read_ts is not None and last_active > last_read_ts,
        "message_count": int(raw.get("message_count") or 0),
        "tool_call_count": int(raw.get("tool_call_count") or meta.get("tool_call_count") or 0),
        "input_tokens": int(raw.get("input_tokens") or 0),
        "output_tokens": int(raw.get("output_tokens") or 0),
        "cache_read_tokens": int(meta.get("cache_read_tokens") or 0),
        "cache_write_tokens": int(meta.get("cache_write_tokens") or 0),
        "reasoning_tokens": int(meta.get("reasoning_tokens") or 0),
        "estimated_cost_usd": float(raw.get("estimated_cost_usd") or 0.0),
        "actual_cost_usd": meta.get("actual_cost_usd"),
        "preview": raw.get("preview") if raw.get("preview") is not None else (meta.get("preview") or ""),
        "outcome": raw.get("outcome") if raw.get("outcome") is not None else meta.get("outcome"),
        "runtime_revision": (
            int(raw["runtime_revision"])
            if raw.get("runtime_revision") is not None
            else int(meta.get("runtime_revision") or 0)
        ),
        "runtime_generation": (
            int(raw["runtime_generation"])
            if raw.get("runtime_generation") is not None
            else (int(meta["runtime_generation"]) if meta.get("runtime_generation") is not None else None)
        ),
        "transcript_revision": (
            int(raw["transcript_revision"])
            if raw.get("transcript_revision") is not None
            else int(meta.get("transcript_revision") or 0)
        ),
        "active_turn_state": raw.get("active_turn_state") or "idle",
        "transcript_s3_key": raw.get("transcript_s3_key"),
        "state_version": int(raw.get("state_version") or 1),
    }
    if full and "model_config" in meta:
        row["model_config"] = meta["model_config"]
    if full:
        for key in ("system_prompt", "origin_json", "transport_profile", "expiry_finalized",
                    "git_metadata_generation", "compression_failure_cooldown_until", "compression_failure_error",
                    "compression_fallback_streak", "compression_ineffective_count", "compression_recovery_deadline",
                    "compression_overload_streak"):
            if key in meta:
                row[key] = meta[key]
    return row


def aurora_message_to_desktop_row(
    raw: dict[str, Any], *, session_id: Optional[str] = None
) -> dict[str, Any]:
    """Convert a control-plane message row into the dict shape expected by _project_for_display."""
    meta = raw.get("metadata") if isinstance(raw.get("metadata"), dict) else {}
    ts = _iso_to_epoch(raw.get("created_at")) or 0.0
    msg: dict[str, Any] = {
        "id": int(raw["id"]),
        "session_id": raw.get("session_id") or session_id,
        "role": raw.get("role") or "user",
        "content": raw.get("content"),
        "tool_name": raw.get("tool_name"),
        "tool_call_id": raw.get("tool_call_id"),
        "tool_calls": raw.get("tool_calls"),
        "attachments": raw.get("attachments") or [],
        "token_count": raw.get("token_count"),
        "finish_reason": raw.get("finish_reason"),
        "timestamp": ts,
        "message_uid": raw.get("message_uid"),
        "channel": raw.get("channel") or "chat",
        "active": 1 if meta.get("active", True) else 0,
        "compacted": 1 if meta.get("compacted", False) else 0,
    }
    for key in ("display_kind", "display_metadata", "reasoning", "reasoning_content", "platform_message_id"):
        if key in meta and meta[key] is not None:
            msg[key] = meta[key]
    if meta.get("observed"):
        msg["observed"] = True
    if meta.get("_compressed_summary"):
        msg["_compressed_summary"] = True
    for extra_key in (
        "api_content", "effect_disposition", "reasoning_details",
        "codex_reasoning_items", "codex_message_items",
        "absorbed_message_uids", "tool_call_uids", "tool_call_uid",
        "display_order",
    ):
        if extra_key in meta and meta[extra_key] is not None:
            msg[extra_key] = meta[extra_key]
    return msg


def aurora_message_to_conversation_row(
    raw_or_desktop: dict[str, Any], *, session_id: Optional[str] = None
) -> dict[str, Any]:
    """Convert an Aurora message dict (raw or desktop-normalized) into the exact SQLite row dict
    expected by ``SessionDB._rows_to_conversation``, ``_dedupe_display_generations``, and
    ``agent.transcript_repair.transcript_row_snapshot``."""
    meta = raw_or_desktop.get("metadata") if isinstance(raw_or_desktop.get("metadata"), dict) else {}

    def _pick(key: str, default: Any = None) -> Any:
        if key in raw_or_desktop and raw_or_desktop[key] is not None:
            return raw_or_desktop[key]
        if key in meta and meta[key] is not None:
            return meta[key]
        return default

    def _as_json_text(val: Any) -> Optional[str]:
        if val is None or val == "":
            return None
        if isinstance(val, str):
            return val
        try:
            return json.dumps(val, ensure_ascii=False)
        except (TypeError, ValueError):
            return None

    content = _pick("content")
    if isinstance(content, (list, dict)):
        content = _as_json_text(content)
    ts = _pick("timestamp")
    if ts is None:
        ts = _iso_to_epoch(raw_or_desktop.get("created_at")) or 0.0
    row_id = _pick("id")
    active_raw = _pick("active", 1)
    compacted_raw = _pick("compacted", 0)
    return {
        "id": int(row_id) if row_id is not None else 0,
        "session_id": _pick("session_id") or session_id or "",
        "role": _pick("role") or "user",
        "content": content,
        "tool_call_id": _pick("tool_call_id"),
        "tool_calls": _as_json_text(_pick("tool_calls")),
        "tool_name": _pick("tool_name"),
        "effect_disposition": _pick("effect_disposition"),
        "finish_reason": _pick("finish_reason"),
        "reasoning": _pick("reasoning"),
        "reasoning_content": _pick("reasoning_content"),
        "reasoning_details": _as_json_text(_pick("reasoning_details")),
        "codex_reasoning_items": _as_json_text(_pick("codex_reasoning_items")),
        "codex_message_items": _as_json_text(_pick("codex_message_items")),
        "platform_message_id": _pick("platform_message_id"),
        "observed": 1 if _pick("observed") else 0,
        "_compressed_summary": 1 if _pick("_compressed_summary") else 0,
        "timestamp": float(ts or 0.0),
        "token_count": _pick("token_count"),
        "active": 1 if active_raw else 0,
        "compacted": 1 if compacted_raw else 0,
        "display_order": _pick("display_order"),
        "api_content": _pick("api_content"),
        "display_kind": _pick("display_kind"),
        "display_metadata": _as_json_text(_pick("display_metadata")),
        "message_uid": _pick("message_uid"),
        "absorbed_message_uids": _as_json_text(_pick("absorbed_message_uids")),
        "tool_call_uids": _as_json_text(_pick("tool_call_uids")),
        "tool_call_uid": _pick("tool_call_uid"),
    }


# ---------------------------------------------------------------------------
# Read API (used by web_routers/sessions.py and web_routers/profiles.py)
# ---------------------------------------------------------------------------


def list_sessions(
    *,
    profile_name: Optional[str] = None,
    archived: str = "exclude",
    order: str = "last_activity",
    offset: int = 0,
    limit: int = 20,
    min_messages: int = 0,
    source: Optional[str] = None,
    sources: Optional[list[str]] = None,
    exclude_sources: Optional[list[str]] = None,
    cwd_prefix: Optional[str] = None,
    parent_session_id: Optional[str] = None,
    title: Optional[str] = None,
    include_hidden: bool = False,
    include_pinned: bool = True,
    include_children: Optional[bool] = None,
    include_subagents: bool = False,
    full: bool = False,
    now: Optional[float] = None,
) -> dict[str, Any]:
    """Fetch a paged session list + profile_totals from Aurora control plane."""
    cp_order = "created" if order == "created" else "last_activity"
    effective_include_children = (
        bool(include_children) if include_children is not None else bool(parent_session_id)
    )
    params: dict[str, Any] = {
        "archived": archived,
        "order": cp_order,
        "offset": max(0, int(offset)),
        "limit": max(0, int(limit)),
        "min_messages": max(0, int(min_messages)),
        "include_hidden": str(bool(include_hidden)).lower(),
        "include_pinned": str(bool(include_pinned)).lower(),
        "include_children": str(effective_include_children).lower(),
        "include_subagents": str(bool(include_subagents)).lower(),
    }
    if profile_name and profile_name != "all":
        params["profile_name"] = profile_name
    if source:
        params["source"] = source
    if sources:
        params["sources"] = ",".join(sources)
    if exclude_sources:
        params["exclude_sources"] = ",".join(exclude_sources)
    if cwd_prefix:
        params["cwd_prefix"] = cwd_prefix
    if parent_session_id:
        params["parent_session_id"] = parent_session_id
    if title is not None and title != "":
        params["title"] = title

    cache_key = (aurora_cp_url(), tuple(sorted((k, str(v)) for k, v in params.items())))

    def _fetch_list_bytes() -> bytes:
        try:
            resp = _get_client().get("/v1/sessions", params=params)
            resp.raise_for_status()
            return encode_json_bytes(resp.json())
        except Exception as exc:
            raise AuroraSessionsError(f"GET /v1/sessions failed: {exc}") from exc

    raw_bytes = (
        _LIST_READ_CACHE.get_or_fetch(cache_key, _fetch_list_bytes, ttl_s=_READ_CACHE_TTL_S)
        if poller_reads_active()
        else _fetch_list_bytes()
    )
    data = decode_json_bytes(raw_bytes)

    now_ts = time.time() if now is None else now
    rows = [
        aurora_session_to_desktop_row(item, now=now_ts, full=full)
        for item in (data.get("sessions") or ())
    ]
    profile_totals = {
        str(k): int(v) for k, v in (data.get("profile_totals") or {}).items()
    }
    total = int(data.get("total", sum(profile_totals.values())))
    return {
        "sessions": rows,
        "total": total,
        "profile_totals": profile_totals,
        "limit": int(data.get("limit", limit)),
        "offset": int(data.get("offset", offset)),
    }


def get_session(
    session_id: str, *, profile_name: Optional[str] = None, now: Optional[float] = None
) -> Optional[dict[str, Any]]:
    """Fetch a single session detail row (including ``_lineage_ids``) from Aurora, or None on 404."""
    params: dict[str, Any] = {}
    prof_scope = ""
    if profile_name and profile_name != "all":
        params["profile_name"] = profile_name
        prof_scope = str(profile_name)
    cache_key = (aurora_cp_url(), str(session_id), prof_scope)

    def _fetch_session_bytes() -> Optional[bytes]:
        try:
            resp = _get_client().get(f"/v1/sessions/{_url_quote(str(session_id), safe='')}", params=params)
            if resp.status_code == 404:
                return None
            resp.raise_for_status()
            return encode_json_bytes(resp.json())
        except Exception as exc:
            raise AuroraSessionsError(f"GET /v1/sessions/{session_id} failed: {exc}") from exc

    # SessionDB.get_session backs gateway decision and CAS reads
    # (runtime_revision / expected_revision): only pollers may see cached rows.
    raw_bytes = (
        _SESSION_READ_CACHE.get_or_fetch(
            cache_key,
            _fetch_session_bytes,
            ttl_s=_READ_CACHE_TTL_S,
            should_cache=lambda val: val is not None,
        )
        if poller_reads_active()
        else _fetch_session_bytes()
    )
    if raw_bytes is None:
        return None
    data = decode_json_bytes(raw_bytes)

    raw = data.get("session")
    if not isinstance(raw, dict):
        return None
    row = aurora_session_to_desktop_row(raw, now=now, full=True)
    lineage_ids = data.get("lineage_ids")
    row["_lineage_ids"] = list(lineage_ids) if isinstance(lineage_ids, list) and lineage_ids else [row["id"]]
    return row


_MAX_BATCH_SESSION_IDS = 500


def get_sessions_batch(
    session_ids: Iterable[str],
    *,
    profile_name: Optional[str] = None,
    include_lineage: bool = False,
    now: Optional[float] = None,
) -> dict[str, dict[str, Any]]:
    """Fetch sessions via chunked ``POST /v1/sessions/batch`` (falling back to ``get_session`` on 404/405)."""
    wanted = list(dict.fromkeys(str(s) for s in (session_ids or ()) if s))
    if not wanted:
        return {}
    now_ts = time.time() if now is None else now
    prof = (profile_name or "").strip()
    prof_scope = prof if (prof and prof != "all") else None
    result: dict[str, dict[str, Any]] = {}
    for offset in range(0, len(wanted), _MAX_BATCH_SESSION_IDS):
        chunk = wanted[offset : offset + _MAX_BATCH_SESSION_IDS]
        payload: dict[str, Any] = {"session_ids": chunk}
        if prof_scope:
            payload["profile_name"] = prof_scope
        if include_lineage:
            payload["include_lineage"] = True
        try:
            resp = _get_client().post("/v1/sessions/batch", json=payload)
            if resp.status_code in (404, 405):
                for sid in wanted[offset:]:
                    row = get_session(sid, profile_name=prof_scope, now=now_ts)
                    if row is not None:
                        result[sid] = row
                return result
            resp.raise_for_status()
            data = resp.json()
            raw_sessions = data.get("sessions") if isinstance(data, dict) else None
            if not isinstance(raw_sessions, dict):
                raise ValueError("invalid sessions batch payload")
        except AuroraSessionsError:
            raise
        except Exception as exc:
            raise AuroraSessionsError(f"POST /v1/sessions/batch failed: {exc}") from exc
        raw_lineages = data.get("lineage_ids") if isinstance(data.get("lineage_ids"), dict) else {}
        for sid in chunk:
            raw = raw_sessions.get(sid)
            if not isinstance(raw, dict):
                continue
            row = aurora_session_to_desktop_row(raw, now=now_ts, full=True)
            if include_lineage:
                lin = raw_lineages.get(sid)
                row["_lineage_ids"] = list(lin) if isinstance(lin, list) and lin else [row["id"]]
            result[sid] = row
    return result


def get_messages(
    session_id: str,
    *,
    profile_name: Optional[str] = None,
    limit: int = 500,
    offset: int = 0,
    order: str = "latest",
    after_id: Optional[int] = None,
    channel: str = "all",
    include_ancestors: bool = True,
    include_inactive: bool = False,
    include_compacted: bool = False,
) -> Optional[dict[str, Any]]:
    """Fetch messages for a session from Aurora. Returns None if session does not exist."""
    params: dict[str, Any] = {
        "channel": channel,
        "limit": max(0, int(limit)),
        "offset": max(0, int(offset)),
        "order": "latest" if order == "latest" else "oldest",
        "include_ancestors": str(bool(include_ancestors)).lower(),
        "include_inactive": str(bool(include_inactive)).lower(),
        "include_compacted": str(bool(include_compacted)).lower(),
    }
    if after_id is not None:
        params["after_id"] = int(after_id)
    if profile_name and profile_name != "all":
        params["profile_name"] = profile_name

    try:
        resp = _get_client().get(f"/v1/sessions/{_url_quote(str(session_id), safe='')}/messages", params=params)
        if resp.status_code == 404:
            return None
        resp.raise_for_status()
        data = resp.json()
    except Exception as exc:
        raise AuroraSessionsError(f"GET /v1/sessions/{session_id}/messages failed: {exc}") from exc

    if data.get("session_found") is False:
        return None

    resolved_sid = str(data.get("session_id") or session_id)
    messages = [
        aurora_message_to_desktop_row(m, session_id=resolved_sid)
        for m in (data.get("messages") or ())
    ]
    out: dict[str, Any] = {
        "session_id": resolved_sid,
        "messages": messages,
    }
    if after_id is not None:
        out["anchor_found"] = bool(data.get("anchor_found", True))
        out["has_more"] = bool(data.get("has_more", False))
    return out


def search_sessions(
    q: str,
    *,
    profile_name: Optional[str] = None,
    source: Optional[str] = None,
    sources: Optional[list[str]] = None,
    exclude_sources: Optional[list[str]] = None,
    limit: int = 20,
    now: Optional[float] = None,
) -> list[dict[str, Any]]:
    """Search sessions by ID, title, and message content via Aurora."""
    needle = (q or "").strip()
    if not needle:
        return []
    params: dict[str, Any] = {"q": needle, "limit": max(1, min(int(limit), 100))}
    if profile_name and profile_name != "all":
        params["profile_name"] = profile_name
    if source:
        params["source"] = source
    if sources:
        params["sources"] = ",".join(sources)
    if exclude_sources:
        params["exclude_sources"] = ",".join(exclude_sources)

    try:
        resp = _get_client().get("/v1/sessions/search", params=params)
        resp.raise_for_status()
        data = resp.json()
    except Exception as exc:
        raise AuroraSessionsError(f"GET /v1/sessions/search failed: {exc}") from exc

    now_ts = time.time() if now is None else now
    results: list[dict[str, Any]] = []
    for item in data.get("results") or ():
        row = aurora_session_to_desktop_row(item, now=now_ts)
        row["session_id"] = item.get("session_id") or row["id"]
        row["lineage_root"] = item.get("lineage_root") or row["lineage_id"]
        row["snippet"] = item.get("snippet") or row.get("preview") or ""
        row["role"] = item.get("role")
        row["session_started"] = row["started_at"]
        results.append(row)
    return results


# ---------------------------------------------------------------------------
# Fail-safe Write-Through API (called from SessionDB and web_routers)
# ---------------------------------------------------------------------------


def sync_upsert_session(session_id: str, **fields: Any) -> bool:
    """Idempotent write-through upsert of session state to Aurora. Never raises."""
    if not session_id or not is_aurora_sessions_enabled():
        return False
    payload = {k: v for k, v in fields.items() if v is not None}
    try:
        resp = _get_client().put(
            f"/v1/sessions/{_url_quote(str(session_id), safe='')}",
            json=payload,
            timeout=_write_timeout(),
        )
        resp.raise_for_status()
        invalidate_session_cache(session_id)
        return True
    except Exception as exc:
        logger.warning(
            "Aurora write-through PUT /v1/sessions/%s failed: %s", session_id, exc, exc_info=True
        )
        return False


def _merge_fidelity_meta(meta: dict[str, Any], **fields: Any) -> None:
    """Copy replay-fidelity message fields (reasoning/codex items/api_content/uids) into ``meta`` when set."""
    for key, value in fields.items():
        if value is not None:
            meta[key] = value


def sync_append_message(
    session_id: str,
    *,
    role: str,
    content: Any = None,
    message_uid: Optional[str] = None,
    tool_name: Optional[str] = None,
    tool_call_id: Optional[str] = None,
    tool_calls: Any = None,
    token_count: Optional[int] = None,
    finish_reason: Optional[str] = None,
    timestamp: Any = None,
    display_kind: Optional[str] = None,
    display_metadata: Any = None,
    reasoning: Optional[str] = None,
    reasoning_content: Optional[str] = None,
    platform_message_id: Optional[str] = None,
    observed: bool = False,
    compressed_summary: bool = False,
    profile_name: Optional[str] = None,
    source: Optional[str] = None,
    reasoning_details: Any = None,
    codex_reasoning_items: Any = None,
    codex_message_items: Any = None,
    api_content: Any = None,
    effect_disposition: Optional[str] = None,
    tool_call_uids: Any = None,
    absorbed_message_uids: Any = None,
    tool_call_uid: Optional[str] = None,
) -> bool:
    """Idempotent write-through append of one message to Aurora (S3 PNG offload handled by :8780). Never raises."""
    if not session_id or not is_aurora_sessions_enabled():
        return False
    serialized_content = _serialize_content_for_cp(content)
    channel = _classify_channel(role, serialized_content, display_kind)
    meta: dict[str, Any] = {}
    if display_kind:
        meta["display_kind"] = display_kind
    if isinstance(display_metadata, dict) and display_metadata:
        meta["display_metadata"] = display_metadata
    if reasoning:
        meta["reasoning"] = reasoning
    if reasoning_content:
        meta["reasoning_content"] = reasoning_content
    if platform_message_id:
        meta["platform_message_id"] = platform_message_id
    if observed:
        meta["observed"] = True
    if compressed_summary:
        meta["_compressed_summary"] = True

    _merge_fidelity_meta(meta, reasoning_details=reasoning_details, codex_reasoning_items=codex_reasoning_items,
                         codex_message_items=codex_message_items, api_content=api_content,
                         effect_disposition=effect_disposition, tool_call_uids=tool_call_uids,
                         absorbed_message_uids=absorbed_message_uids, tool_call_uid=tool_call_uid)

    body: dict[str, Any] = {
        "role": role,
        "channel": channel,
        "content": serialized_content,
        "auto_create_session": True,
        "metadata": meta,
    }
    if message_uid:
        body["message_uid"] = message_uid
    if tool_name is not None:
        body["tool_name"] = tool_name
    if tool_call_id is not None:
        body["tool_call_id"] = tool_call_id
    if tool_calls is not None:
        body["tool_calls"] = tool_calls
    if token_count is not None:
        body["token_count"] = int(token_count)
    if finish_reason is not None:
        body["finish_reason"] = finish_reason
    if timestamp is not None:
        body["created_at"] = timestamp
    if profile_name:
        body["profile_name"] = profile_name
    if source:
        body["source"] = source

    try:
        resp = _get_client().post(
            f"/v1/sessions/{_url_quote(str(session_id), safe='')}/messages",
            json=body,
            timeout=_write_timeout(),
        )
        resp.raise_for_status()
        invalidate_session_cache(session_id)
        return True
    except Exception as exc:
        logger.warning(
            "Aurora write-through POST /v1/sessions/%s/messages failed: %s",
            session_id,
            exc,
            exc_info=True,
        )
        return False


def sync_delete_session(session_id: str) -> bool:
    """Idempotent write-through delete of one session from Aurora. Never raises."""
    if not session_id or not is_aurora_sessions_enabled():
        return False
    try:
        resp = _get_client().delete(
            f"/v1/sessions/{_url_quote(str(session_id), safe='')}",
            timeout=_write_timeout(),
        )
        resp.raise_for_status()
        invalidate_session_cache(session_id)
        return True
    except Exception as exc:
        logger.warning(
            "Aurora write-through DELETE /v1/sessions/%s failed: %s",
            session_id,
            exc,
            exc_info=True,
        )
        return False


def sync_delete_sessions(session_ids: Iterable[str]) -> int:
    """Idempotent write-through delete of multiple sessions from Aurora. Never raises."""
    if not is_aurora_sessions_enabled():
        return 0
    ok = 0
    for sid in session_ids:
        if sid and sync_delete_session(str(sid)):
            ok += 1
    return ok


# ---------------------------------------------------------------------------
# Stage C: Primary Postgres/Aurora Write & Runtime Fencing API (zero SQLite)
# ---------------------------------------------------------------------------


def _raise_if_refusal(resp: httpx.Response) -> None:
    if resp.status_code in (400, 404, 409):
        reason = "not_found" if resp.status_code == 404 else "invalid_params"
        detail_msg: Optional[str] = None
        try:
            body = resp.json()
            det = body.get("detail")
            if isinstance(det, dict):
                reason = str(det.get("reason") or reason)
                detail_msg = str(det.get("detail")) if det.get("detail") is not None else None
            elif isinstance(det, str):
                detail_msg = det
                if det in (
                    "revision_conflict", "stale_epoch", "stale_generation",
                    "admission_conflict", "queue_full", "not_found", "invalid_params",
                    "session_idle", "admission_started", "unknown_execution",
                ):
                    reason = det
        except (ValueError, TypeError, AttributeError, httpx.HTTPError):
            logger.debug("Failed to parse Aurora refusal body (status=%s)", resp.status_code, exc_info=True)
        raise AuroraRuntimeRefusal(reason, detail=detail_msg, status_code=resp.status_code)


def primary_upsert_session(session_id: str, **fields: Any) -> dict[str, Any]:
    """Primary-mode idempotent session upsert. Raises AuroraSessionsError on failure."""
    return _primary_put_session(session_id, fields, ensure=False)


def primary_ensure_session(session_id: str, **fields: Any) -> dict[str, Any]:
    """Atomically fill unset creation metadata; requires the CP ensure endpoint.

    No existence read or ordinary-PUT fallback: older/unavailable control planes
    must fail closed rather than overwrite another creator's stable metadata.
    """
    return _primary_put_session(session_id, fields, ensure=True)


def _primary_put_session(session_id: str, fields: dict[str, Any], *, ensure: bool) -> dict[str, Any]:
    payload = {k: v for k, v in fields.items() if v is not None}
    path = f"/v1/sessions/{_url_quote(str(session_id), safe='')}" + ("/ensure" if ensure else "")
    try:
        resp = _get_client().put(path, json=payload, timeout=_read_timeout())
        _raise_if_refusal(resp)
        resp.raise_for_status()
        if not ensure:
            # Preserve ordinary upsert's cache behavior even on malformed JSON.
            invalidate_session_cache(session_id)
        data = resp.json()
        if ensure:
            row = data.get("session") if isinstance(data, dict) else None
            if not isinstance(row, dict) or row.get("id") != str(session_id):
                raise ValueError("ensure response missing matching session")
            invalidate_session_cache(session_id)
        else:
            row = data.get("session") or {}
        return row
    except AuroraRuntimeRefusal:
        raise
    except Exception as exc:
        raise AuroraSessionsError(f"PUT {path} failed: {exc}") from exc


def primary_update_lifecycle_state(session_id: str, operation: str, **fields: Any) -> dict[str, Any]:
    """Atomic existing-only update. Requires the CP lifecycle-state endpoint."""
    try:
        resp = _get_client().patch(
            f"/v1/sessions/{_url_quote(str(session_id), safe='')}/lifecycle-state",
            json={"operation": operation, **fields}, timeout=_read_timeout(),
        )
        _raise_if_refusal(resp)
        resp.raise_for_status()
        data = resp.json()
        if not isinstance(data, dict) or type(data.get("updated")) is not bool:
            raise ValueError("lifecycle-state response missing boolean updated")
        row = data.get("session")
        if (row is not None and not isinstance(row, dict)) or (data["updated"] and not row):
            raise ValueError("lifecycle-state response missing session")
        invalidate_session_cache(session_id)
        return data
    except AuroraRuntimeRefusal:
        raise
    except (httpx.HTTPError, ValueError, TypeError) as exc:
        raise AuroraSessionsError(f"PATCH lifecycle-state for {session_id} failed: {exc}") from exc


def primary_update_compression_state(
    session_id: str, values: dict[str, Any], *, merge_max: Iterable[str] = (),
) -> bool:
    """Update an existing session's compression state atomically in Postgres.

    Requires the compression-state endpoint: never fall back to a session upsert
    or a client-side read/modify/write on older control planes.
    """
    try:
        resp = _get_client().patch(
            f"/v1/sessions/{_url_quote(str(session_id), safe='')}/compression-state",
            json={"values": values, "merge_max": list(merge_max)},
            timeout=_read_timeout(),
        )
        _raise_if_refusal(resp)
        resp.raise_for_status()
        data = resp.json()
        if not isinstance(data, dict) or type(data.get("updated")) is not bool:
            raise ValueError("compression-state response missing boolean updated")
        invalidate_session_cache(session_id)
        return data["updated"]
    except AuroraRuntimeRefusal:
        raise
    except (httpx.HTTPError, ValueError, TypeError) as exc:
        raise AuroraSessionsError(f"PATCH compression-state for {session_id} failed: {exc}") from exc


def primary_append_message(
    session_id: str,
    *,
    role: str,
    content: Any = None,
    message_uid: Optional[str] = None,
    tool_name: Optional[str] = None,
    tool_call_id: Optional[str] = None,
    tool_calls: Any = None,
    token_count: Optional[int] = None,
    finish_reason: Optional[str] = None,
    timestamp: Any = None,
    display_kind: Optional[str] = None,
    display_metadata: Any = None,
    reasoning: Optional[str] = None,
    reasoning_content: Optional[str] = None,
    platform_message_id: Optional[str] = None,
    observed: bool = False,
    compressed_summary: bool = False,
    profile_name: Optional[str] = None,
    source: Optional[str] = None,
    reasoning_details: Any = None,
    codex_reasoning_items: Any = None,
    codex_message_items: Any = None,
    api_content: Any = None,
    effect_disposition: Optional[str] = None,
    tool_call_uids: Any = None,
    absorbed_message_uids: Any = None,
    tool_call_uid: Optional[str] = None,
) -> int:
    """Primary-mode idempotent message append returning the Postgres messages.id."""
    serialized_content = _serialize_content_for_cp(content)
    channel = _classify_channel(role, serialized_content, display_kind)
    meta: dict[str, Any] = {}
    if display_kind:
        meta["display_kind"] = display_kind
    if isinstance(display_metadata, dict) and display_metadata:
        meta["display_metadata"] = display_metadata
    if reasoning:
        meta["reasoning"] = reasoning
    if reasoning_content:
        meta["reasoning_content"] = reasoning_content
    if platform_message_id:
        meta["platform_message_id"] = platform_message_id
    if observed:
        meta["observed"] = True
    if compressed_summary:
        meta["_compressed_summary"] = True

    _merge_fidelity_meta(meta, reasoning_details=reasoning_details, codex_reasoning_items=codex_reasoning_items,
                         codex_message_items=codex_message_items, api_content=api_content,
                         effect_disposition=effect_disposition, tool_call_uids=tool_call_uids,
                         absorbed_message_uids=absorbed_message_uids, tool_call_uid=tool_call_uid)

    body: dict[str, Any] = {
        "role": role,
        "channel": channel,
        "content": serialized_content,
        "auto_create_session": True,
        "metadata": meta,
    }
    if message_uid:
        body["message_uid"] = message_uid
    if tool_name is not None:
        body["tool_name"] = tool_name
    if tool_call_id is not None:
        body["tool_call_id"] = tool_call_id
    if tool_calls is not None:
        body["tool_calls"] = tool_calls
    if token_count is not None:
        body["token_count"] = int(token_count)
    if finish_reason is not None:
        body["finish_reason"] = finish_reason
    if timestamp is not None:
        body["created_at"] = timestamp
    if profile_name:
        body["profile_name"] = profile_name
    if source:
        body["source"] = source

    try:
        resp = _get_client().post(
            f"/v1/sessions/{_url_quote(str(session_id), safe='')}/messages",
            json=body,
            timeout=_read_timeout(),
        )
        _raise_if_refusal(resp)
        resp.raise_for_status()
        invalidate_session_cache(session_id)
        msg = resp.json().get("message") or {}
        return int(msg.get("id") or 0)
    except AuroraRuntimeRefusal:
        raise
    except Exception as exc:
        raise AuroraSessionsError(f"POST /v1/sessions/{session_id}/messages failed: {exc}") from exc


def primary_delete_session(session_id: str) -> bool:
    """Primary-mode idempotent session deletion."""
    try:
        resp = _get_client().delete(
            f"/v1/sessions/{_url_quote(str(session_id), safe='')}",
            timeout=_read_timeout(),
        )
        if resp.status_code == 404:
            return False
        resp.raise_for_status()
        invalidate_session_cache(session_id)
        return bool(resp.json().get("deleted"))
    except Exception as exc:
        raise AuroraSessionsError(f"DELETE /v1/sessions/{session_id} failed: {exc}") from exc


def allocate_runtime_epoch(*, profile_name: str = "default", instance_id: str) -> int:
    """Allocate a monotonically increasing fencing epoch from Postgres."""
    try:
        resp = _get_client().post(
            "/v1/runtime/epochs",
            json={"profile_name": profile_name or "default", "instance_id": instance_id},
            timeout=_read_timeout(),
        )
        _raise_if_refusal(resp)
        resp.raise_for_status()
        return int(resp.json()["epoch"])
    except AuroraRuntimeRefusal:
        raise
    except Exception as exc:
        raise AuroraSessionsError(f"POST /v1/runtime/epochs failed: {exc}") from exc


def mutate_session_atomic(
    session_id: str,
    *,
    epoch: Optional[int] = None,
    profile_name: str = "default",
    principal_id: str,
    request_id: str,
    expected_revision: int,
    operation: str,
    payload: dict[str, Any],
    expected_generation: Optional[int] = None,
) -> dict[str, Any]:
    """Execute an atomic revision/generation-fenced mutation in Postgres."""
    body: dict[str, Any] = {
        "profile_name": profile_name or "default",
        "principal_id": principal_id,
        "request_id": request_id,
        "expected_revision": expected_revision,
        "operation": operation,
        "payload": payload,
    }
    if epoch is not None:
        body["epoch"] = int(epoch)
    if expected_generation is not None:
        body["expected_generation"] = int(expected_generation)

    try:
        resp = _get_client().post(
            f"/v1/sessions/{_url_quote(str(session_id), safe='')}/mutate",
            json=body,
            timeout=_read_timeout(),
        )
        _raise_if_refusal(resp)
        resp.raise_for_status()
        invalidate_session_cache(session_id)
        return resp.json()
    except AuroraRuntimeRefusal:
        raise
    except Exception as exc:
        raise AuroraSessionsError(f"POST /v1/sessions/{session_id}/mutate failed: {exc}") from exc


def create_admission(
    session_id: str,
    *,
    epoch: Optional[int] = None,
    profile_name: str = "default",
    principal_id: Optional[str] = None,
    request_id: Optional[str] = None,
    intent: str = "queue",
    payload: Optional[dict[str, Any]] = None,
    admission_id: Optional[str] = None,
) -> dict[str, Any]:
    """Admit a queued/steer/redirect input in Postgres."""
    body: dict[str, Any] = {
        "profile_name": profile_name or "default",
        "intent": intent,
        "payload": payload or {},
    }
    if epoch is not None:
        body["epoch"] = int(epoch)
    if principal_id is not None:
        body["principal_id"] = principal_id
    if request_id is not None:
        body["request_id"] = request_id
    if admission_id is not None:
        body["admission_id"] = admission_id

    try:
        resp = _get_client().post(
            f"/v1/sessions/{_url_quote(str(session_id), safe='')}/admissions",
            json=body,
            timeout=_read_timeout(),
        )
        _raise_if_refusal(resp)
        resp.raise_for_status()
        invalidate_session_cache(session_id)
        return resp.json()["admission"]
    except AuroraRuntimeRefusal:
        raise
    except Exception as exc:
        raise AuroraSessionsError(f"POST /v1/sessions/{session_id}/admissions failed: {exc}") from exc


def _patch_admission_raw(
    admission_id: str,
    *,
    epoch: Optional[int] = None,
    profile_name: Optional[str] = None,
    status: Optional[str] = None,
    outcome: Optional[str] = None,
    expected_status: Optional[str] = None,
    expected_generation: Optional[int] = None,
    payload: Optional[dict[str, Any]] = None,
    result: Optional[str] = None,
    steer_generation: Optional[int] = None,
    revert_steer: bool = False,
    transfers: Optional[dict[str, bool]] = None,
    expected_owner_epoch: Optional[int] = None,
) -> dict[str, Any]:
    """Send PATCH /v1/admissions/{admission_id} and return the decoded JSON envelope."""
    fields: dict[str, Any] = {
        "epoch": int(epoch) if epoch is not None else None,
        "profile_name": profile_name,
        "status": status,
        "outcome": outcome,
        "expected_status": expected_status,
        "expected_generation": int(expected_generation) if expected_generation is not None else None,
        "payload": payload,
        "result": result,
        "steer_generation": int(steer_generation) if steer_generation is not None else None,
        "revert_steer": True if revert_steer else None,
        "transfers": {str(k): bool(v) for k, v in transfers.items()} if transfers is not None else None,
        "expected_owner_epoch": int(expected_owner_epoch) if expected_owner_epoch is not None else None,
    }
    body = {k: v for k, v in fields.items() if v is not None}

    try:
        resp = _get_client().patch(
            f"/v1/admissions/{_url_quote(str(admission_id), safe='')}",
            json=body,
            timeout=_read_timeout(),
        )
        _raise_if_refusal(resp)
        resp.raise_for_status()
        invalidate_session_cache()
        return resp.json()
    except AuroraRuntimeRefusal:
        raise
    except Exception as exc:
        raise AuroraSessionsError(f"PATCH /v1/admissions/{admission_id} failed: {exc}") from exc


def patch_admission(
    admission_id: str,
    *,
    epoch: Optional[int] = None,
    profile_name: Optional[str] = None,
    status: Optional[str] = None,
    outcome: Optional[str] = None,
    expected_status: Optional[str] = None,
    expected_generation: Optional[int] = None,
    payload: Optional[dict[str, Any]] = None,
    result: Optional[str] = None,
    steer_generation: Optional[int] = None,
    revert_steer: bool = False,
    transfers: Optional[dict[str, bool]] = None,
    return_replayed: bool = False,
    expected_owner_epoch: Optional[int] = None,
) -> Any:
    """Advance an admission lifecycle state atomically in Postgres."""
    data = _patch_admission_raw(
        admission_id,
        epoch=epoch,
        profile_name=profile_name,
        status=status,
        outcome=outcome,
        expected_status=expected_status,
        expected_generation=expected_generation,
        payload=payload,
        result=result,
        steer_generation=steer_generation,
        revert_steer=revert_steer,
        transfers=transfers,
        expected_owner_epoch=expected_owner_epoch,
    )
    adm = data["admission"]
    if return_replayed:
        return adm, bool(data.get("replayed", False))
    return adm


def revert_steer_admission(
    admission_id: str,
    *,
    epoch: int,
    profile_name: Optional[str] = None,
    expected_generation: int,
) -> bool:
    """Atomically revert an undelivered steer transfer back to queued in Postgres."""
    data = _patch_admission_raw(
        admission_id,
        epoch=epoch,
        profile_name=profile_name,
        expected_generation=expected_generation,
        revert_steer=True,
    )
    return bool(data.get("reverted", False))


def list_admissions(
    session_id: str,
    *,
    pending_only: bool = True,
    status: Optional[str] = None,
    limit: int = 100,
) -> list[dict[str, Any]]:
    """List session admissions from Postgres."""
    params: dict[str, Any] = {
        "pending_only": str(bool(pending_only)).lower(),
        "limit": max(1, min(int(limit), 500)),
    }
    if status is not None:
        params["status"] = status
    try:
        resp = _get_client().get(
            f"/v1/sessions/{_url_quote(str(session_id), safe='')}/admissions",
            params=params,
            timeout=_read_timeout(),
        )
        _raise_if_refusal(resp)
        resp.raise_for_status()
        return list(resp.json().get("admissions") or [])
    except AuroraRuntimeRefusal:
        raise
    except Exception as exc:
        raise AuroraSessionsError(f"GET /v1/sessions/{session_id}/admissions failed: {exc}") from exc


def claim_admission(
    session_id: str,
    *,
    epoch: Optional[int] = None,
    profile_name: str = "default",
    head_admission_id: Optional[str] = None,
) -> Optional[dict[str, Any]] | bool:
    """Atomically claim the FIFO head queued admission from Postgres."""
    body: dict[str, Any] = {"profile_name": profile_name or "default"}
    if epoch is not None:
        body["epoch"] = int(epoch)
    if head_admission_id is not None:
        body["head_admission_id"] = head_admission_id
    try:
        resp = _get_client().post(
            f"/v1/sessions/{_url_quote(str(session_id), safe='')}/admissions/claim",
            json=body,
            timeout=_read_timeout(),
        )
        _raise_if_refusal(resp)
        resp.raise_for_status()
        invalidate_session_cache(session_id)
        data = resp.json()
        if data.get("head_changed"):
            return False
        return data.get("admission")
    except AuroraRuntimeRefusal:
        raise
    except Exception as exc:
        raise AuroraSessionsError(f"POST /v1/sessions/{session_id}/admissions/claim failed: {exc}") from exc


def get_admission(admission_id: str) -> Optional[dict[str, Any]]:
    """Fetch one runtime admission by id from Postgres (None on 404)."""
    if not admission_id:
        return None
    try:
        resp = _get_client().get(
            f"/v1/admissions/{_url_quote(str(admission_id), safe='')}",
            timeout=_read_timeout(),
        )
        if resp.status_code == 404:
            return None
        _raise_if_refusal(resp)
        resp.raise_for_status()
        data = resp.json()
        return data.get("admission") if isinstance(data, dict) and "admission" in data else data
    except AuroraRuntimeRefusal as exc:
        if exc.status_code == 404 or exc.reason == "not_found":
            return None
        raise
    except Exception as exc:
        raise AuroraSessionsError(f"GET /v1/admissions/{admission_id} failed: {exc}") from exc


def recover_runtime(*, epoch: int, profile_name: str = "default") -> int:
    """Mark stale started admissions & workers from older epochs as unknown in Postgres."""
    try:
        resp = _get_client().post(
            "/v1/runtime/recover",
            json={"epoch": int(epoch), "profile_name": profile_name or "default"},
            timeout=_read_timeout(),
        )
        _raise_if_refusal(resp)
        resp.raise_for_status()
        invalidate_session_cache()
        return int(resp.json().get("recovered") or 0)
    except AuroraRuntimeRefusal:
        raise
    except Exception as exc:
        raise AuroraSessionsError(f"POST /v1/runtime/recover failed: {exc}") from exc


# ---------------------------------------------------------------------------
# Stage C Part A & B: Usage, Timeline, Events, Outcome, Mute, Stats, Gateway
# ---------------------------------------------------------------------------


def update_session_usage(
    session_id: str,
    *,
    input_tokens: int = 0,
    output_tokens: int = 0,
    cache_read_tokens: int = 0,
    cache_write_tokens: int = 0,
    reasoning_tokens: int = 0,
    estimated_cost_usd: Optional[float] = None,
    actual_cost_usd: Optional[float] = None,
    api_call_count: int = 0,
    model: Optional[str] = None,
    billing_provider: Optional[str] = None,
    billing_base_url: Optional[str] = None,
    billing_mode: Optional[str] = None,
    absolute: bool = False,
    profile_name: str = "default",
    source: Optional[str] = None,
    strict: bool = False,
) -> Optional[dict[str, Any]]:
    body: dict[str, Any] = {
        "input_tokens": int(input_tokens or 0),
        "output_tokens": int(output_tokens or 0),
        "cache_read_tokens": int(cache_read_tokens or 0),
        "cache_write_tokens": int(cache_write_tokens or 0),
        "reasoning_tokens": int(reasoning_tokens or 0),
        "api_call_count": int(api_call_count or 0),
        "absolute": bool(absolute),
        "profile_name": profile_name or "default",
    }
    if estimated_cost_usd is not None:
        body["estimated_cost_usd"] = float(estimated_cost_usd)
    if actual_cost_usd is not None:
        body["actual_cost_usd"] = float(actual_cost_usd)
    if model is not None:
        body["model"] = model
    if billing_provider is not None:
        body["billing_provider"] = billing_provider
    if billing_base_url is not None:
        body["billing_base_url"] = billing_base_url
    if billing_mode is not None:
        body["billing_mode"] = billing_mode
    if source is not None:
        body["source"] = source
    try:
        resp = _get_client().post(
            f"/v1/sessions/{_url_quote(str(session_id), safe='')}/usage",
            json=body,
            timeout=_read_timeout() if strict else _write_timeout(),
        )
        resp.raise_for_status()
        invalidate_session_cache(session_id)
        return resp.json()
    except Exception as exc:
        if strict:
            raise AuroraSessionsError(f"POST /v1/sessions/{session_id}/usage failed: {exc}") from exc
        logger.warning("Aurora usage write-through failed for %s: %s", session_id, exc)
        return None


def get_usage_totals(
    *,
    profile_name: Optional[str] = None,
    min_messages: int = 1,
    include_archived: bool = False,
) -> dict[str, Any]:
    params: dict[str, Any] = {
        "min_messages": max(0, int(min_messages)),
        "include_archived": str(bool(include_archived)).lower(),
    }
    if profile_name and profile_name != "all":
        params["profile_name"] = profile_name
    try:
        resp = _get_client().get("/v1/usage/totals", params=params, timeout=_read_timeout())
        resp.raise_for_status()
        return resp.json()
    except Exception as exc:
        raise AuroraSessionsError(f"GET /v1/usage/totals failed: {exc}") from exc


def get_session_timeline(
    session_id: str,
    *,
    limit: int = 500,
    after_row_id: int = 0,
    profile_name: Optional[str] = None,
) -> Optional[dict[str, Any]]:
    params: dict[str, Any] = {"limit": limit, "after_row_id": after_row_id}
    if profile_name and profile_name != "all":
        params["profile_name"] = profile_name
    try:
        resp = _get_client().get(f"/v1/sessions/{_url_quote(str(session_id), safe='')}/timeline", params=params, timeout=_read_timeout())
        if resp.status_code == 404:
            return None
        resp.raise_for_status()
        return resp.json()
    except Exception as exc:
        raise AuroraSessionsError(f"GET /v1/sessions/{session_id}/timeline failed: {exc}") from exc


def get_session_messages_around(
    session_id: str,
    *,
    row_id: int,
    limit: int = 120,
    profile_name: Optional[str] = None,
) -> Optional[dict[str, Any]]:
    params: dict[str, Any] = {"row_id": int(row_id), "limit": int(limit)}
    if profile_name and profile_name != "all":
        params["profile_name"] = profile_name
    try:
        resp = _get_client().get(f"/v1/sessions/{_url_quote(str(session_id), safe='')}/messages/around", params=params, timeout=_read_timeout())
        if resp.status_code == 404:
            return None
        resp.raise_for_status()
        data = resp.json()
        sid = str(data.get("session_id") or session_id)
        data["messages"] = [aurora_message_to_desktop_row(m, session_id=sid) for m in (data.get("messages") or ())]
        return data
    except Exception as exc:
        raise AuroraSessionsError(f"GET /v1/sessions/{session_id}/messages/around failed: {exc}") from exc


def get_session_events(
    session_id: str,
    *,
    event_kind: Optional[str] = None,
    after_id: int = 0,
    limit: int = 200,
    include_ancestors: bool = True,
    profile_name: Optional[str] = None,
) -> Optional[dict[str, Any]]:
    params: dict[str, Any] = {
        "after_id": int(after_id),
        "limit": int(limit),
        "include_ancestors": str(bool(include_ancestors)).lower(),
    }
    if event_kind:
        params["event_kind"] = event_kind
    if profile_name and profile_name != "all":
        params["profile_name"] = profile_name
    try:
        resp = _get_client().get(f"/v1/sessions/{_url_quote(str(session_id), safe='')}/events", params=params, timeout=_read_timeout())
        if resp.status_code == 404:
            return None
        resp.raise_for_status()
        return resp.json()
    except Exception as exc:
        raise AuroraSessionsError(f"GET /v1/sessions/{session_id}/events failed: {exc}") from exc


def get_session_outcome(
    session_id: str, *, profile_name: Optional[str] = None
) -> Optional[dict[str, Any]]:
    params = {"profile_name": profile_name} if (profile_name and profile_name != "all") else {}
    try:
        resp = _get_client().get(f"/v1/sessions/{_url_quote(str(session_id), safe='')}/outcome", params=params, timeout=_read_timeout())
        if resp.status_code == 404:
            return None
        resp.raise_for_status()
        return resp.json()
    except Exception as exc:
        raise AuroraSessionsError(f"GET /v1/sessions/{session_id}/outcome failed: {exc}") from exc


def set_session_outcome(
    session_id: str, outcome: dict[str, Any], *, profile_name: Optional[str] = None
) -> Optional[dict[str, Any]]:
    body: dict[str, Any] = {"outcome": outcome}
    if profile_name and profile_name != "all":
        body["profile_name"] = profile_name
    try:
        resp = _get_client().post(f"/v1/sessions/{_url_quote(str(session_id), safe='')}/outcome", json=body, timeout=_read_timeout())
        if resp.status_code == 404:
            return None
        resp.raise_for_status()
        invalidate_session_cache(session_id)
        return resp.json()
    except Exception as exc:
        raise AuroraSessionsError(f"POST /v1/sessions/{session_id}/outcome failed: {exc}") from exc


def refresh_session_outcome(
    session_id: str, *, trigger: str = "derived", profile_name: Optional[str] = None,
    process_evidence: Optional[dict[str, Any]] = None, processes: Optional[list[dict[str, Any]]] = None,
    process_source: Optional[str] = None, processes_error: Optional[str] = None,
    live_process_ids: Optional[list[str]] = None,
) -> Optional[dict[str, Any]]:
    """``process_evidence`` (or explicit ``process_source`` with ``processes`` / ``processes_error`` / ``live_process_ids``)
    is the calling host's own process reading: the control plane has no process registry and keeps one inventory per source."""
    body: dict[str, Any] = {"trigger": trigger, **(process_evidence or {})}
    if profile_name and profile_name != "all":
        body["profile_name"] = profile_name
    for key, val in (("processes", processes), ("process_source", process_source),
                     ("processes_error", processes_error), ("live_process_ids", live_process_ids)):
        if val is not None:
            body[key] = val
    try:
        url = f"/v1/sessions/{_url_quote(str(session_id), safe='')}/refresh-outcome"
        resp = _get_client().post(url, json=body, timeout=_read_timeout())
        if resp.status_code == 404:
            return None
        resp.raise_for_status()
        invalidate_session_cache(session_id)
        return resp.json()
    except Exception as exc:
        raise AuroraSessionsError(f"POST /v1/sessions/{session_id}/refresh-outcome failed: {exc}") from exc


def mute_session(
    session_id: str,
    muted: bool,
    *,
    outcome: Optional[dict[str, Any]] = None,
    profile_name: Optional[str] = None,
) -> Optional[dict[str, Any]]:
    body: dict[str, Any] = {"muted": bool(muted)}
    if outcome is not None:
        body["outcome"] = outcome
    if profile_name and profile_name != "all":
        body["profile_name"] = profile_name
    try:
        resp = _get_client().post(f"/v1/sessions/{_url_quote(str(session_id), safe='')}/mute", json=body, timeout=_read_timeout())
        if resp.status_code == 404:
            return None
        resp.raise_for_status()
        invalidate_session_cache(session_id)
        return resp.json()
    except Exception as exc:
        raise AuroraSessionsError(f"POST /v1/sessions/{session_id}/mute failed: {exc}") from exc


def get_session_stats(*, profile_name: Optional[str] = None) -> dict[str, Any]:
    params = {"profile_name": profile_name} if (profile_name and profile_name != "all") else {}
    try:
        resp = _get_client().get("/v1/sessions/stats", params=params, timeout=_read_timeout())
        resp.raise_for_status()
        return resp.json()
    except Exception as exc:
        raise AuroraSessionsError(f"GET /v1/sessions/stats failed: {exc}") from exc


def count_empty_sessions(*, profile_name: Optional[str] = None) -> int:
    params = {"profile_name": profile_name} if (profile_name and profile_name != "all") else {}
    try:
        resp = _get_client().get("/v1/sessions/empty/count", params=params, timeout=_read_timeout())
        resp.raise_for_status()
        return int(resp.json().get("count") or 0)
    except Exception as exc:
        raise AuroraSessionsError(f"GET /v1/sessions/empty/count failed: {exc}") from exc


def delete_empty_sessions(*, profile_name: Optional[str] = None) -> int:
    params = {"profile_name": profile_name} if (profile_name and profile_name != "all") else {}
    try:
        resp = _get_client().delete("/v1/sessions/empty", params=params, timeout=_read_timeout())
        resp.raise_for_status()
        invalidate_session_cache()
        return int(resp.json().get("deleted") or 0)
    except Exception as exc:
        raise AuroraSessionsError(f"DELETE /v1/sessions/empty failed: {exc}") from exc


def get_latest_descendant(
    session_id: str, *, profile_name: Optional[str] = None
) -> Optional[dict[str, Any]]:
    params = {"profile_name": profile_name} if (profile_name and profile_name != "all") else {}
    try:
        resp = _get_client().get(f"/v1/sessions/{_url_quote(str(session_id), safe='')}/latest-descendant", params=params, timeout=_read_timeout())
        if resp.status_code == 404:
            return None
        resp.raise_for_status()
        return resp.json()
    except Exception as exc:
        raise AuroraSessionsError(f"GET /v1/sessions/{session_id}/latest-descendant failed: {exc}") from exc


def find_gateway_peer(
    *,
    source: str,
    session_key: Optional[str] = None,
    chat_id: Optional[str] = None,
    chat_type: Optional[str] = None,
    user_id: Optional[str] = None,
    thread_id: Optional[str] = None,
    profile_name: Optional[str] = None,
) -> Optional[dict[str, Any]]:
    params: dict[str, Any] = {"source": source}
    for k, v in (
        ("session_key", session_key), ("chat_id", chat_id), ("chat_type", chat_type),
        ("user_id", user_id), ("thread_id", thread_id), ("profile_name", profile_name),
    ):
        if v is not None:
            params[k] = str(v)
    try:
        resp = _get_client().get("/v1/gateway/peer", params=params, timeout=_read_timeout())
        resp.raise_for_status()
        raw = resp.json().get("session")
        return aurora_session_to_desktop_row(raw, full=True) if isinstance(raw, dict) else None
    except Exception as exc:
        raise AuroraSessionsError(f"GET /v1/gateway/peer failed: {exc}") from exc


def load_gateway_routing(*, scope: str = "") -> dict[str, str]:
    try:
        resp = _get_client().get("/v1/gateway/routing", params={"scope": scope}, timeout=_read_timeout())
        resp.raise_for_status()
        return dict(resp.json().get("entries") or {})
    except Exception as exc:
        raise AuroraSessionsError(f"GET /v1/gateway/routing failed: {exc}") from exc


def save_gateway_routing(session_key: str, entry_json: str, *, scope: str = "") -> None:
    try:
        resp = _get_client().put(
            "/v1/gateway/routing",
            json={"scope": scope, "session_key": session_key, "entry_json": entry_json},
            timeout=_read_timeout(),
        )
        resp.raise_for_status()
    except Exception as exc:
        raise AuroraSessionsError(f"PUT /v1/gateway/routing failed: {exc}") from exc


def replace_gateway_routing(entries: dict[str, str], *, scope: str = "") -> None:
    try:
        resp = _get_client().post(
            "/v1/gateway/routing/replace",
            json={"scope": scope, "entries": entries},
            timeout=_read_timeout(),
        )
        resp.raise_for_status()
    except Exception as exc:
        raise AuroraSessionsError(f"POST /v1/gateway/routing/replace failed: {exc}") from exc


def get_session_by_title(
    title: str, *, profile_name: Optional[str] = None
) -> Optional[dict[str, Any]]:
    if not title:
        return None
    res = list_sessions(
        profile_name=profile_name,
        archived="include",
        include_hidden=True,
        include_pinned=False,
        title=title,
        limit=10,
        full=True,
    )
    for row in res.get("sessions") or ():
        if row.get("title") == title:
            return row
    return None


def list_child_sessions(
    parent_session_id: str, *, profile_name: Optional[str] = None, limit: int = 100
) -> list[dict[str, Any]]:
    if not parent_session_id:
        return []
    res = list_sessions(
        profile_name=profile_name,
        archived="include",
        include_hidden=True,
        include_pinned=False,
        parent_session_id=parent_session_id,
        order="created",
        limit=limit,
        full=True,
    )
    rows = [r for r in (res.get("sessions") or ()) if r.get("parent_session_id") == parent_session_id]
    rows.sort(key=lambda r: (float(r.get("started_at") or 0.0), str(r.get("id") or "")))
    return rows


def get_distinct_session_cwds(
    *, profile_name: Optional[str] = None, include_archived: bool = False
) -> list[dict[str, Any]]:
    params: dict[str, Any] = {"include_archived": str(bool(include_archived)).lower()}
    if profile_name and profile_name != "all":
        params["profile_name"] = profile_name
    try:
        resp = _get_client().get("/v1/sessions/cwds", params=params, timeout=_read_timeout())
        if resp.status_code == 200:
            return list(resp.json().get("cwds") or [])
    except (httpx.HTTPError, OSError, ValueError, TypeError, KeyError):
        logger.debug("Aurora /v1/sessions/cwds unavailable; falling back to list_sessions", exc_info=True)
    # Graceful fallback for older servers/test fakes without /v1/sessions/cwds.
    res = list_sessions(
        profile_name=profile_name,
        archived="include" if include_archived else "exclude",
        include_hidden=True,
        include_pinned=False,
        limit=5000,
    )
    agg: dict[str, dict[str, Any]] = {}
    for row in res.get("sessions") or ():
        cwd = (row.get("cwd") or "").strip()
        if not cwd:
            continue
        last_active = float(row.get("ended_at") or row.get("last_active") or row.get("started_at") or 0.0)
        entry = agg.get(cwd)
        if entry is None:
            agg[cwd] = {"cwd": cwd, "sessions": 1, "last_active": last_active}
        else:
            entry["sessions"] += 1
            entry["last_active"] = max(entry["last_active"], last_active)
    return sorted(agg.values(), key=lambda x: (-x["last_active"], x["cwd"]))


def list_profile_admissions(
    *,
    profile_name: Optional[str] = None,
    statuses: Optional[list[str]] = None,
    limit: int = 500,
) -> list[dict[str, Any]]:
    """List runtime admissions across a profile (boot recovery, idle checks, unattended settle)."""
    params: dict[str, Any] = {"limit": max(1, min(int(limit), 2000))}
    if profile_name and profile_name != "all":
        params["profile_name"] = profile_name
    if statuses:
        params["statuses"] = ",".join(statuses)
    try:
        resp = _get_client().get("/v1/runtime/admissions", params=params, timeout=_read_timeout())
        if resp.status_code == 404:
            return []
        resp.raise_for_status()
        return list(resp.json().get("admissions") or [])
    except Exception as exc:
        raise AuroraSessionsError(f"GET /v1/runtime/admissions failed: {exc}") from exc



