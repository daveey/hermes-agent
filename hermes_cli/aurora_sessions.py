"""Aurora Serverless v2 (PostgreSQL 17) + S3 sessions client for Hermes.

Talks to the local ``hermes-control-plane`` API (default ``http://127.0.0.1:8780``)
over a thread-safe keep-alive ``httpx.Client`` pool. Gated by
``HERMES_AURORA_SESSIONS=1`` so rollback to local SQLite is instantaneous.
"""

from __future__ import annotations

import logging
import os
import threading
import time
from typing import Any, Iterable, Optional
from urllib.parse import quote as _url_quote

import httpx

from hermes_cli.aurora_pytest_guard import (
    cp_env_token_candidates as _cp_env_token_candidates,
    live_cp_refusal_message as _live_cp_refusal_message,
)
from hermes_cli.aurora_read_cache import (
    SingleFlightTTLCache,
    decode_json_bytes,
    encode_json_bytes,
    poller_reads_active,
)
from hermes_cli.aurora_sessions_rows import (
    aurora_message_to_desktop_row,
    aurora_session_to_desktop_row,
)

logger = logging.getLogger(__name__)

DEFAULT_AURORA_CP_URL = "http://127.0.0.1:8780"
_TRUTHY = frozenset({"1", "true", "yes", "on"})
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

_CLIENT_LOCK = threading.Lock()
_SHARED_CLIENT: Optional[httpx.Client] = None
_SHARED_CLIENT_KEY: Optional[tuple[str, str]] = None
_TEST_CLIENT_OVERRIDE: Optional[httpx.Client] = None


class AuroraSessionsError(RuntimeError):
    """Raised when an Aurora control-plane read fails (network, timeout, 5xx)."""


_SQLITE_SESSION_DB_NAMES = frozenset({
    "state.db", "state.db-wal", "state.db-shm",
    "shared-state.db", "shared-state.db-wal", "shared-state.db-shm",
})


def is_aurora_primary_enabled() -> bool:
    """Return True when Postgres/Aurora is the sole primary store (zero SQLite state.db)."""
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


def _detach_stale_client(failed_client: httpx.Client) -> None:
    """Compare-and-swap detach of ``failed_client`` after a keep-alive disconnect.

    Unlike :func:`close_client`, this never closes the client synchronously out from under
    other threads mid-request, and never tears down a newer healthy pool (ABA-safe).
    GC closes the detached pool once in-flight references unwind.
    """
    global _SHARED_CLIENT, _SHARED_CLIENT_KEY
    with _CLIENT_LOCK:
        if _SHARED_CLIENT is failed_client:
            _SHARED_CLIENT = None
            _SHARED_CLIENT_KEY = None


_TRANSIENT_TRANSPORT_ERRORS = (
    httpx.RemoteProtocolError,
    httpx.ConnectError,
    httpx.ReadError,
    httpx.WriteError,
    httpx.PoolTimeout,
    httpx.ConnectTimeout,
)
_GET_RETRY_DELAYS_S: tuple[float, ...] = (0.15, 0.5)


def _get_with_retry(path: str, *, params: Optional[dict[str, Any]] = None, timeout: Optional[float] = None) -> httpx.Response:
    """Execute an idempotent GET against the control plane, retrying stale keep-alive disconnects
    and brief control-plane restarts. When ``_TEST_CLIENT_OVERRIDE`` is set, runs once with no retry."""
    delays: tuple[float, ...] = () if _TEST_CLIENT_OVERRIDE is not None else _GET_RETRY_DELAYS_S
    kwargs: dict[str, Any] = {}
    if params is not None:
        kwargs["params"] = params
    if timeout is not None:
        kwargs["timeout"] = timeout
    for delay in (*delays, None):
        client = _get_client()
        try:
            return client.get(path, **kwargs)
        except _TRANSIENT_TRANSPORT_ERRORS as exc:
            if isinstance(exc, httpx.RemoteProtocolError) and _TEST_CLIENT_OVERRIDE is None:
                _detach_stale_client(client)
            if delay is None:
                raise
            if delay > 0:
                time.sleep(delay)
    raise AssertionError("unreachable")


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
            resp = _get_with_retry(f"/v1/sessions/{_url_quote(str(session_id), safe='')}", params=params)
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


# ---------------------------------------------------------------------------
# Runtime Admissions, Usage, Outcome & Lineage Read Helpers
# ---------------------------------------------------------------------------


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
        resp = _get_with_retry(
            f"/v1/sessions/{_url_quote(str(session_id), safe='')}/admissions",
            params=params,
            timeout=_read_timeout(),
        )
        resp.raise_for_status()
        return list(resp.json().get("admissions") or [])
    except Exception as exc:
        raise AuroraSessionsError(f"GET /v1/sessions/{session_id}/admissions failed: {exc}") from exc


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



