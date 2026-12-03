"""Authenticated Aurora receiving door; raw session history remains read-only."""
from __future__ import annotations

import asyncio
import threading
import time
from pathlib import Path

from fastapi import APIRouter, HTTPException, Query, Request
from pydantic import BaseModel, ConfigDict, Field

from persistence.aurora._messages import AuroraMessages
from persistence.core.errors import (
    AuthorityRefusal, Conflict, PersistenceError, SessionRowMissing,
)
from persistence.core.identity import SessionId
from persistence_assembly import open_persistence, open_persistence_reader, profile_scope

router = APIRouter()


class ReceiveNotices(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    include_lineage: bool = True
    limit: int = Field(200, ge=1, le=1000)


def _authenticated_scope(request: Request):
    # Unlike generic history endpoints, receive is a write. Require a real
    # principal even if mounted without the outer dashboard middleware.
    from hermes_cli.web_server_sessions import _session_mutation_context
    from hermes_constants import get_hermes_home

    native = getattr(request.state, "native_http_principal", None)
    home = Path(native["profile_id"]) if native is not None else get_hermes_home()
    scope = profile_scope(home=home)
    _session_mutation_context(request, None)
    # profile is only an assertion about the authenticated door, never a
    # storage selector. Check repeated values too (no last-value smuggling).
    if any(value != scope.name for value in request.query_params.getlist("profile")):
        raise HTTPException(403, detail="profile_scope_mismatch")
    return scope


def _query_keys(request: Request, allowed: set[str]) -> None:
    if set(request.query_params) - allowed:
        raise HTTPException(422, detail="unsupported_notice_parameter")
    if any(len(request.query_params.getlist(key)) != 1 for key in request.query_params):
        raise HTTPException(422, detail="duplicate_notice_parameter")


_UNENROLLED_TTL_S = 120.0
_UNENROLLED_LOCK = threading.Lock()
_UNENROLLED_CACHE: dict[tuple[int, str, str, bool], tuple[float, dict[str, object]]] = {}


def _call(scope, session_id: str, *, receive: bool, **params):
    cache_key = (id(open_persistence), scope.name, session_id, bool(params.get("include_lineage", True)))
    if receive:
        now = time.monotonic()
        with _UNENROLLED_LOCK:
            cached = _UNENROLLED_CACHE.get(cache_key)
            if cached is not None and (now - cached[0]) < _UNENROLLED_TTL_S:
                raise HTTPException(409, detail=dict(cached[1]))
    try:
        handle = open_persistence(scope) if receive else open_persistence_reader(scope.profile_dir)
        with handle as store:
            messages = store.messages
            if not isinstance(messages, AuroraMessages):
                raise HTTPException(409, detail={"code": "notice_receiver_requires_aurora"})
            # Exact session id only. CP performs owner/lineage checks, enrollment
            # checks and the sole materialization transaction. No prefix lookup,
            # continuation rewriting, local ACK, or session creation here.
            method = messages.receive_session_notices if receive else messages.session_notices
            return method(SessionId(session_id), **params)
    except SessionRowMissing as exc:
        raise HTTPException(404, detail="Session not found") from exc
    except AuthorityRefusal as exc:
        status = 409 if exc.reason == "notice_receiver_not_enrolled" else 403
        detail = {"code": exc.reason, "detail": exc.detail}
        if receive and exc.reason == "notice_receiver_not_enrolled":
            with _UNENROLLED_LOCK:
                if len(_UNENROLLED_CACHE) >= 512:
                    _UNENROLLED_CACHE.clear()
                _UNENROLLED_CACHE[cache_key] = (time.monotonic(), detail)
        raise HTTPException(status, detail=detail) from exc
    except Conflict as exc:
        raise HTTPException(409, detail="notice_receiver_conflict") from exc
    except PersistenceError as exc:
        raise HTTPException(503, detail="notice_receiver_unavailable") from exc


@router.post("/api/sessions/{session_id}/notices/receive")
async def receive_session_notices(session_id: str, request: Request, body: ReceiveNotices):
    scope = _authenticated_scope(request)
    _query_keys(request, {"profile"})
    return await asyncio.to_thread(_call, scope, session_id, receive=True, **body.model_dump())


@router.get("/api/sessions/{session_id}/notices")
async def get_session_notices(
    session_id: str, request: Request, include_lineage: bool = True,
    limit: int = Query(200, ge=1, le=1000), after_delivery_id: int = Query(0, ge=0),
):
    scope = _authenticated_scope(request)
    _query_keys(request, {"profile", "include_lineage", "limit", "after_delivery_id"})
    return await asyncio.to_thread(
        _call, scope, session_id, receive=False, include_lineage=include_lineage,
        limit=limit, after_delivery_id=after_delivery_id,
    )
