"""Message search over the control plane's ``/v1/sessions/search`` (Postgres GIN FTS)."""

from __future__ import annotations

import re
from typing import Any, Collection, Optional, Sequence

from ..conversation.search import (
    MAX_SEARCH_QUERY_CHARS,
    SEARCH_RESULT_FIELDS,
    SearchContext,
    SearchHit,
    SearchIndexRebuildStatus,
    SearchSort,
    SessionSearch,
)
from ..core.identity import MessageId, SessionId
from ._base import UnsupportedRepository
from ._codec import epoch

__all__ = ["AuroraSearch"]

_ALLOWED_FIELDS = frozenset(SEARCH_RESULT_FIELDS)
_TOKEN_RE = re.compile(r'"[^"]*"|\S+')
_SEARCH_PAGE_MAX = 500


def _csv(values: Optional[Sequence[str]]) -> Optional[str]:
    return ",".join(values) if values else None


def _matches_hit(
    item: dict[str, Any],
    *,
    compacted_in_session: Optional[str],
    sid_set: Optional[set[str]],
    role_set: Optional[set[str]],
    after_ts: Optional[int],
    before_ts: Optional[int],
) -> bool:
    sid = str(item.get("session_id") or item.get("id") or "")
    if not sid:
        return False
    if compacted_in_session and sid != compacted_in_session:
        return False
    if sid_set is not None and sid not in sid_set:
        return False
    if role_set is not None and item.get("role") not in role_set:
        return False
    started = epoch(item.get("session_started") if item.get("session_started") is not None else item.get("started_at"))
    if after_ts is not None and (started is None or started < after_ts):
        return False
    return not (before_ts is not None and (started is None or started >= before_ts))


def _opt_message_id(raw: dict[str, Any]) -> Optional[MessageId]:
    mid = raw.get("message_id")
    if isinstance(mid, int) and not isinstance(mid, bool):
        return MessageId(mid)
    if isinstance(mid, str) and mid.isdigit():
        return MessageId(int(mid))
    # Message-mode hits may expose numeric row id as ``id`` alongside ``session_id``.
    rid = raw.get("id")
    if isinstance(rid, int) and not isinstance(rid, bool) and raw.get("session_id"):
        return MessageId(rid)
    return None


def _project_hit(raw: dict[str, Any], wanted: Optional[frozenset[str]]) -> SearchHit:
    def keep(name: str) -> bool:
        return wanted is None or name in wanted

    sid_val = raw.get("session_id") or raw.get("id")
    msg_id = _opt_message_id(raw) if keep("id") else None
    ts = epoch(raw.get("timestamp") if raw.get("timestamp") is not None else raw.get("created_at"))
    started = epoch(raw.get("session_started") if raw.get("session_started") is not None else raw.get("started_at"))
    if ts is None:
        ts = started
    ctx_items: tuple[SearchContext, ...] = ()
    if keep("context"):
        raw_ctx = raw.get("context") or ()
        ctx_items = tuple(
            SearchContext(role=str(c.get("role") or ""), content=str(c.get("content") or ""))
            for c in raw_ctx
            if isinstance(c, dict)
        )
    return SearchHit(
        message_id=msg_id,
        session_id=SessionId(str(sid_val)) if keep("session_id") and sid_val else None,
        role=(str(raw["role"]) if raw.get("role") is not None else None) if keep("role") else None,
        snippet=(str(raw["snippet"]) if raw.get("snippet") is not None else None) if keep("snippet") else None,
        timestamp=ts if keep("timestamp") else None,
        tool_name=(str(raw["tool_name"]) if raw.get("tool_name") is not None else None) if keep("tool_name") else None,
        source=(str(raw["source"]) if raw.get("source") is not None else None) if keep("source") else None,
        model=(str(raw["model"]) if raw.get("model") is not None else None) if keep("model") else None,
        session_started=started if keep("session_started") else None,
        context=ctx_items,
    )


class AuroraSearch(UnsupportedRepository):
    """``SessionSearch`` backed by ``GET /v1/sessions/search`` (Postgres FTS; local index maintenance is a no-op)."""

    _name = "search"
    _protocol = SessionSearch

    def rebuild_search_index(self) -> int:
        # Remote Postgres GIN index is maintained continuously by the database.
        return 0

    def retry_deferred_search_recovery(self) -> bool:
        return False

    def search_index_rebuild_status(self) -> Optional[SearchIndexRebuildStatus]:
        return None

    def any_term_query(self, query: str) -> Optional[str]:
        text = (query or "").strip()
        if not text:
            return None
        tokens = _TOKEN_RE.findall(text)
        if any(tok in ("OR", "NOT") for tok in tokens):
            return None
        units = [tok for tok in tokens if tok != "AND"]
        if len(units) < 2:
            return None
        return " OR ".join(units)

    def search_messages(
        self,
        query: str,
        *,
        source_filter: Optional[Sequence[str]] = None,
        exclude_sources: Optional[Sequence[str]] = None,
        role_filter: Optional[Sequence[str]] = None,
        limit: int = 20,
        offset: int = 0,
        sort: SearchSort = SearchSort.RELEVANCE,
        include_inactive: bool = False,
        fields: Optional[Collection[str]] = None,
        after_ts: Optional[int] = None,
        before_ts: Optional[int] = None,
        session_ids: Optional[Sequence[str]] = None,
        compacted_in_session: Optional[str] = None,
    ) -> tuple[SearchHit, ...]:
        if fields is not None:
            if isinstance(fields, (str, bytes)):
                raise TypeError("fields must be a collection of field names, not a string")
            unknown = set(fields) - _ALLOWED_FIELDS
            if unknown:
                raise ValueError(f"unknown search result fields: {sorted(unknown)}")
            wanted: Optional[frozenset[str]] = frozenset(fields)
        else:
            wanted = None

        text = (query or "").strip()[:MAX_SEARCH_QUERY_CHARS]
        if not text or limit == 0:
            return ()
        if source_filter is not None and len(source_filter) == 0:
            return ()
        if session_ids is not None and len(session_ids) == 0:
            return ()

        safe_offset = max(0, int(offset))
        has_client_filters = any(v is not None for v in (after_ts, before_ts, session_ids, compacted_in_session))
        stop_at = None if (limit < 0 or sort is SearchSort.OLDEST) else (safe_offset + int(limit))
        page_size = (
            _SEARCH_PAGE_MAX
            if (stop_at is None or has_client_filters)
            else min(_SEARCH_PAGE_MAX, max(1, stop_at))
        )
        base_params: dict[str, Any] = {
            "q": text,
            "profile_name": self._ctx.profile,
            "mode": "messages",
            "sources": _csv(source_filter),
            "exclude_sources": _csv(exclude_sources),
            "include_children": "true",
            "include_subagents": "true",
            "page_size": page_size,
        }
        if role_filter:
            base_params["roles"] = _csv(role_filter)
        if include_inactive:
            base_params["include_inactive"] = "true"
        if compacted_in_session:
            base_params["compacted_in_session"] = compacted_in_session

        role_set = set(role_filter) if role_filter else None
        sid_set = {str(s) for s in session_ids} if session_ids is not None else None
        filtered: list[dict[str, Any]] = []
        before_id: Optional[int] = None
        while True:
            params = dict(base_params)
            if before_id is not None:
                params["before_id"] = before_id
            out = self._ctx.transport.request("GET", "/v1/sessions/search", query=params, entity="search")
            raw_results = [r for r in ((out or {}).get("results") or ()) if isinstance(r, dict)]
            for item in raw_results:
                if _matches_hit(
                    item,
                    compacted_in_session=compacted_in_session,
                    sid_set=sid_set,
                    role_set=role_set,
                    after_ts=after_ts,
                    before_ts=before_ts,
                ):
                    filtered.append(item)
            if stop_at is not None and len(filtered) >= stop_at:
                break
            next_before = (out or {}).get("next_before_id")
            if next_before is None:
                break
            next_id = int(next_before)
            if before_id is not None and next_id >= before_id:
                break
            before_id = next_id

        if sort is SearchSort.NEWEST:
            filtered.sort(
                key=lambda r: epoch(r.get("timestamp") or r.get("created_at") or r.get("started_at")) or 0.0,
                reverse=True,
            )
        elif sort is SearchSort.OLDEST:
            filtered.sort(
                key=lambda r: epoch(r.get("timestamp") or r.get("created_at") or r.get("started_at")) or 0.0,
            )

        sliced = filtered[safe_offset:] if limit < 0 else filtered[safe_offset : safe_offset + limit]
        return tuple(_project_hit(item, wanted) for item in sliced)
