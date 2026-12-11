"""Session rows over the control plane's ``/v1/sessions`` routes."""

from __future__ import annotations

import json
import re
import threading
import time
from collections import OrderedDict
from typing import Any, Mapping, Optional, Sequence

from ..authority.bindings import cron_run_from_request, legacy_cron_run_job
from ..authority.vocabulary import CRON_PRINCIPAL_ID, OwnerRule
from ..conversation.messages import TranscriptRead, TranscriptView
from ..conversation.sessions import (
    CANONICAL_BOT_CHAT_TITLE,
    END_REASON_COMPRESSION,
    END_REASON_SESSION_RESET,
    ERROR_FINISH_REASONS,
    RECOVERABLE_END_REASONS,
    RUNTIME_LOCK_KEY,
    YOLO_KEY,
    ArchiveChange,
    CanonicalTitleLocked,
    CronRunEntry,
    CronRunIdentity,
    DeclaredScopeIdentity,
    DeleteManyOutcome,
    LiveListingFacts,
    LiveListingRow,
    NewSession,
    PendingAdmissionRef,
    PickerFacts,
    PickerRoot,
    PickerSegment,
    RecentBrowseQuery,
    RecentSessionEntry,
    ReplaceSessionConfig,
    RosterSession,
    RosterSessions,
    RosterWorker,
    RuntimeLock,
    SessionCountQuery,
    SessionCwdUsage,
    SessionEdge,
    SessionExists,
    SessionFacetEntry,
    SessionLifecycleStatus,
    SessionLineageKind,
    SessionListEntry,
    SessionListRow,
    SessionOrder,
    SessionQuery,
    SessionRecencyEntry,
    SessionRecord,
    SessionRepository,
    SessionWindow,
    SkillScaffoldedSession,
    TitleConflict,
    TitleSource,
    bound_activity_description,
    is_explicit_close_reason,
    normalize_activity_provenance,
    sanitize_title,
)
from ..core.errors import AuthorityRefusal, CapabilityUnsupported
from ..core.identity import JsonValue, SessionId
from ._base import Context, UnsupportedRepository
from ._codec import new_session_body, session_record
from ._transport import quote
from ._runtime_physical import lifecycle
from ._config_physical import config_state, config_value
from .coordination_cp.prompt_refresh import PromptRefresh
from .coordination_cp.session_identity import SessionIdentity
from .coordination_cp.session_records import SessionRecords
from .coordination_cp.session_hydration import HydratedSessionRecords
from .coordination_cp.catalog_metrics import CatalogMetrics
from .coordination_cp.catalog_counts import CatalogCounts
from .coordination_cp.session_titles import SessionTitles, scalar_title
from .coordination_cp.transaction import CoordinationClient, GraphTransaction

__all__ = ["AuroraSessions"]

_PAGE = 500
_TITLE_PROVENANCE_RANK = {TitleSource.DERIVED: 1, TitleSource.LLM: 2, TitleSource.USER: 3}


def _flag(value: bool) -> str:
    return "true" if value else "false"


def _csv(values: Optional[Sequence[str]]) -> Optional[str]:
    return ",".join(values) if values else None


def _push_local_created_sources(
    params: dict[str, Any],
    exclude_sources: Optional[Sequence[str]],
    local_created_sources: Optional[Sequence[str]],
) -> bool:
    """Push ``local_created_sources`` into CP query ``params`` when representable on wire.

    ``ControlPlaneClient.request`` omits empty-string query values, so an empty
    ``local_created_sources=()`` tuple (exclude all ``source='local'`` rows) is
    expressed by appending ``'local'`` to ``exclude_sources``. Returns ``False``
    only for malformed tokens containing commas or leading/trailing whitespace,
    falling back to client-side filtering.
    """
    if local_created_sources is None:
        return True
    items = list(local_created_sources)
    if not items:
        merged = list(dict.fromkeys([*(exclude_sources or ()), "local"]))
        params["exclude_sources"] = _csv(merged)
        return True
    if all(isinstance(x, str) and x and x.strip() == x and "," not in x for x in items):
        params["local_created_sources"] = ",".join(items)
        return True
    return False


def _cwd_matches(cwd: Optional[str], prefix: str) -> bool:
    if not cwd:
        return False
    clean_prefix = prefix.rstrip("/")
    clean_cwd = cwd.rstrip("/")
    return clean_cwd == clean_prefix or clean_cwd.startswith(clean_prefix + "/")


def _matches_workspace(rec: SessionRecord, workspace: str) -> bool:
    ws = workspace.rstrip("/")
    if rec.git_repo_root:
        return rec.git_repo_root.rstrip("/") == ws
    return _cwd_matches(rec.cwd, ws)


_SESSION_PROFILE_CACHE_MAX = 4096
_SESSION_PROFILE_LOCK = threading.Lock()
_SESSION_PROFILE_CACHE: OrderedDict[tuple[str, str], str] = OrderedDict()


def _profile_cache_scope(ctx: Context) -> str:
    base = getattr(ctx.transport, "base_url", None)
    return str(base) if base else f"transport:{id(ctx.transport)}"


def _record_session_profile(ctx: Context, session_id: str, profile_name: Optional[str]) -> None:
    if not session_id:
        return
    key = (_profile_cache_scope(ctx), str(session_id))
    prof = str(profile_name or "")
    with _SESSION_PROFILE_LOCK:
        _SESSION_PROFILE_CACHE[key] = prof
        _SESSION_PROFILE_CACHE.move_to_end(key)
        while len(_SESSION_PROFILE_CACHE) > _SESSION_PROFILE_CACHE_MAX:
            _SESSION_PROFILE_CACHE.popitem(last=False)


def _invalidate_session_profile(ctx: Context, session_id: str) -> None:
    key = (_profile_cache_scope(ctx), str(session_id))
    with _SESSION_PROFILE_LOCK:
        _SESSION_PROFILE_CACHE.pop(key, None)


def _clear_session_profile_cache() -> None:
    with _SESSION_PROFILE_LOCK:
        _SESSION_PROFILE_CACHE.clear()


class AuroraSessions(UnsupportedRepository):
    _name = "sessions"
    _protocol = SessionRepository

    def __init__(self, ctx: Context, *, creation_context: Context | None = None) -> None:
        super().__init__(ctx)
        self._creation_context = creation_context or ctx

    # ── internal helpers ──

    def _fetch(
        self, session_id: SessionId, *, exact: bool = True
    ) -> Optional[tuple[dict[str, Any], tuple[SessionId, ...]]]:
        """``(row, lineage ids)`` of the session in this profile, else ``None``. The control plane resolves an
        unambiguous id prefix; ``exact`` drops that answer. A row stamped with another profile is never returned."""
        ctx: Context = self._ctx
        sid_str = str(session_id)
        if exact:
            cache_key = (_profile_cache_scope(ctx), sid_str)
            with _SESSION_PROFILE_LOCK:
                cached_prof = _SESSION_PROFILE_CACHE.get(cache_key)
                if cached_prof is not None and cached_prof not in ("", ctx.profile):
                    _SESSION_PROFILE_CACHE.move_to_end(cache_key)
                    return None
            out = ctx.transport.request(
                "GET",
                f"/v1/sessions/{quote(session_id)}",
                entity_id=sid_str,
            )
        else:
            out = ctx.transport.request(
                "GET",
                f"/v1/sessions/{quote(session_id)}",
                query={"profile_name": ctx.profile},
                entity_id=sid_str,
            )
        if not out:
            return None
        row = out.get("session")
        if not isinstance(row, dict) or "id" not in row:
            return None
        _record_session_profile(ctx, str(row["id"]), row.get("profile_name"))
        if row.get("profile_name") not in (None, "", ctx.profile):
            return None
        if exact and str(row["id"]) != sid_str:
            return None
        lineage = out.get("lineage_ids") if isinstance(out.get("lineage_ids"), list) else None
        return row, tuple(SessionId(str(i)) for i in (lineage or [row["id"]]))

    def _owner_query(self) -> dict[str, str]:
        owner = self._creation_context.coordination_owner
        if owner is None:
            return {}
        return {"install_id": owner.install_id, "profile_home": owner.profile_home}

    def _page(self, params: dict[str, Any]) -> dict[str, Any]:
        query = {**params, **self._owner_query()}
        out = self._ctx.transport.request("GET", "/v1/sessions", query=query)
        if isinstance(out, dict):
            for raw in out.get("sessions") or ():
                if isinstance(raw, dict) and raw.get("id"):
                    _record_session_profile(self._ctx, str(raw["id"]), raw.get("profile_name"))
        return out or {}

    def _fetch_all_raw(self, params: dict[str, Any], *, max_rows: Optional[int] = None) -> list[dict[str, Any]]:
        rows: list[dict[str, Any]] = []
        seen: set[str] = set()
        offset = 0
        while True:
            size = _PAGE if max_rows is None else min(_PAGE, max_rows - len(rows))
            if size <= 0:
                break
            page = self._page({**params, "limit": size, "offset": offset})
            fetched = [r for r in (page.get("sessions") or ()) if isinstance(r, dict) and "id" in r]
            for row in fetched:
                sid = str(row["id"])
                if sid not in seen:
                    seen.add(sid)
                    rows.append(row)
            offset += size
            if len(fetched) < size:
                break
        return rows

    @staticmethod
    def _entry(raw: Mapping[str, Any]) -> SessionListEntry:
        record = session_record(raw)
        raw_meta = raw.get("metadata")
        meta: Mapping[str, Any] = raw_meta if isinstance(raw_meta, dict) else {}
        active = record.last_activity_at if record.last_activity_at is not None else record.started_at
        preview = raw.get("preview") if raw.get("preview") is not None else meta.get("preview")
        outcome = raw.get("outcome") if raw.get("outcome") is not None else meta.get("outcome")
        muted = bool(raw.get("muted") or meta.get("muted"))
        return SessionListEntry(
            session=record,
            preview=str(preview or ""),
            unread=record.last_read_at is not None and active > record.last_read_at,
            last_active=active,
            outcome=outcome,
            muted=muted,
        )

    def _patch(self, session_id: SessionId, body: dict[str, Any]) -> bool:
        """One ``PATCH``; False when the row is gone."""
        out = self._ctx.transport.request(
            "PATCH",
            f"/v1/sessions/{quote(session_id)}",
            body=body,
            entity_id=str(session_id),
        )
        return out is not None

    def _patch_lineage(
        self, session_id: SessionId, body: dict[str, Any]
    ) -> Optional[tuple[SessionRecord, tuple[SessionId, ...]]]:
        """The same ``PATCH`` on every row of the session's lineage; the requested row's record before it, else None."""
        self._ctx.require_writable()
        found = self._fetch(session_id)
        if found is None:
            return None
        for member in found[1]:
            self._patch(member, body)
        return session_record(found[0]), found[1]

    # ── reads ──

    def runtime_observation(self, session_id):
        """Labelled typed projection for runtime decisions, never exact hydration."""
        if self._ctx.coordination_owner is None:
            return None
        from .coordination_cp.typed_legacy_runtime import observe

        self._ctx.flush_usage_for_read(skip_running_loop=True)
        return observe(self._ctx, session_id)

    def get(self, session_id: SessionId) -> Optional[SessionRecord]:
        if self._ctx.coordination_owner is not None:
            self._ctx.flush_usage_for_read(skip_running_loop=True)
            return HydratedSessionRecords(self._ctx, session_id).get(session_id)
        found = self._fetch(session_id)
        return session_record(found[0]) if found else None

    def resolve_id(self, id_or_prefix: str) -> Optional[SessionId]:
        if self._ctx.coordination_owner is not None:
            return SessionIdentity(self._ctx, id_or_prefix).resolve(id_or_prefix)
        found = self._fetch(SessionId(id_or_prefix), exact=False)
        return SessionId(str(found[0]["id"])) if found else None

    def owns_session(self, session_id: SessionId) -> bool:
        if self._ctx.coordination_owner is not None:
            return SessionIdentity(self._ctx, session_id).owns(session_id)
        return self._fetch(session_id) is not None

    def store_owner(self) -> Optional[str]:
        return self._ctx.profile

    def records_created_surface(self) -> bool:
        return True

    def get_title(self, session_id: SessionId) -> Optional[str]:
        if self._ctx.coordination_owner is not None:
            return scalar_title(SessionRecords(self._ctx, session_id).rows, session_id)
        record = self.get(session_id)
        return record.title if record else None

    def get_title_source(self, session_id: SessionId) -> Optional[TitleSource]:
        if self._ctx.coordination_owner is not None:
            return scalar_title(SessionRecords(self._ctx, session_id).rows, session_id, source=True)
        record = self.get(session_id)
        return record.title_source if record else None

    def get_by_title(self, title: str) -> Optional[SessionRecord]:
        if self._ctx.coordination_owner is not None:
            return SessionTitles(self._ctx, title_catalog=True).get(title)
        if not title:
            return None
        holders = self._page({
            "profile_name": self._ctx.profile,
            "title": title,
            "archived": "include",
            "include_hidden": "true",
            "include_children": "true",
            "include_subagents": "true",
            "limit": 20,
        }).get("sessions") or ()
        for raw in holders:
            if not isinstance(raw, dict) or "id" not in raw:
                continue
            rec = session_record(raw)
            if rec.title != title:
                continue
            if rec.title == CANONICAL_BOT_CHAT_TITLE and rec.archived and not rec.auto_archived:
                from ._lineage import AuroraLineage

                tip_rec = self.get(AuroraLineage(self._ctx).tip(rec.session_id)) or rec
                if tip_rec.end_reason not in RECOVERABLE_END_REASONS:
                    continue
            return rec
        return None

    def resolve_by_title(self, title: str) -> Optional[SessionId]:
        if self._ctx.coordination_owner is not None:
            return SessionTitles(self._ctx).resolve(title)
        if not title:
            return None
        if title == CANONICAL_BOT_CHAT_TITLE:
            found = self.get_by_title(title)
            return found.session_id if found else None
        pattern = re.compile(rf"^{re.escape(title)} #(\d+)$")
        rows = self._fetch_all_raw({
            "profile_name": self._ctx.profile,
            "order": "created",
            "archived": "include",
            "include_hidden": "true",
            "include_children": "true",
            "include_subagents": "true",
        })
        best_num: Optional[tuple[int, float, SessionId]] = None
        exact_match: Optional[SessionId] = None
        for raw in rows:
            rec = session_record(raw)
            if not rec.title:
                continue
            if rec.title == title and exact_match is None:
                exact_match = rec.session_id
            m = pattern.match(rec.title)
            if m:
                num = int(m.group(1))
                cand = (num, rec.started_at, rec.session_id)
                if best_num is None or cand[:2] > best_num[:2]:
                    best_num = cand
        if best_num is not None:
            return best_num[2]
        return exact_match

    def next_title_in_lineage(self, base_title: str) -> str:
        if self._ctx.coordination_owner is not None:
            return SessionTitles(self._ctx).next(base_title)
        clean = sanitize_title(base_title) or base_title.strip()
        if not clean:
            return clean
        pattern = re.compile(rf"^{re.escape(clean)} #(\d+)$")
        rows = self._fetch_all_raw({
            "profile_name": self._ctx.profile,
            "archived": "include",
            "include_hidden": "true",
            "include_children": "true",
            "include_subagents": "true",
        })
        highest = 0
        for raw in rows:
            t = raw.get("title")
            if not isinstance(t, str):
                continue
            if t == clean:
                highest = max(highest, 1)
            else:
                m = pattern.match(t)
                if m:
                    highest = max(highest, int(m.group(1)))
        return clean if highest == 0 else f"{clean} #{highest + 1}"

    def title_holder(self, title: str, *, excluding: SessionId) -> Optional[SessionId]:
        if self._ctx.coordination_owner is not None:
            return SessionTitles(self._ctx).holder(title, excluding) if title else None
        holders = self._page({
            "profile_name": self._ctx.profile,
            "title": title,
            "archived": "include",
            "include_hidden": "true",
            "include_children": "true",
            "include_subagents": "true",
            "limit": 10,
        }).get("sessions") or ()
        for row in holders:
            if isinstance(row, dict) and row.get("id") and SessionId(str(row["id"])) != excluding:
                return SessionId(str(row["id"]))
        return None

    def get_model_config_value(self, session_id: SessionId, key: str, default: JsonValue = None) -> JsonValue:
        if self._ctx.coordination_owner is not None:
            self._ctx.flush_usage_for_read()
            return config_value(self._ctx, session_id, key, default)
        rec = self.get(session_id)
        if rec is None:
            return default
        return rec.model_config.get(key, default)

    def session_ids_with_model_config_key(self, key: str) -> tuple[SessionId, ...]:
        if self._ctx.coordination_owner is not None:
            from .coordination_cp.catalog_selectors import CatalogSelectors
            return CatalogSelectors(self._ctx).keyed(key)
        rows = self._fetch_all_raw({
            "profile_name": self._ctx.profile,
            "order": "created",
            "archived": "include",
            "include_hidden": "true",
            "include_children": "true",
            "include_subagents": "true",
        })
        out: list[SessionId] = []
        for raw in rows:
            rec = session_record(raw)
            if key in rec.model_config:
                out.append(rec.session_id)
        return tuple(out)

    def recent_model_config_key_ids(self, key: str, limit: int) -> tuple[SessionId, ...]:
        if limit <= 0:
            return ()
        if self._ctx.coordination_owner is not None:
            from .coordination_cp.catalog_selectors import CatalogSelectors
            return CatalogSelectors(self._ctx).keyed(key, limit)
        if limit <= 0:
            return ()
        rows = self._fetch_all_raw({
            "profile_name": self._ctx.profile,
            "order": "created",
            "archived": "include",
            "include_hidden": "true",
            "include_children": "true",
            "include_subagents": "true",
        })
        out: list[SessionId] = []
        for raw in rows:
            rec = session_record(raw)
            if rec.end_reason == END_REASON_COMPRESSION:
                continue
            if key in rec.model_config:
                out.append(rec.session_id)
                if len(out) >= limit:
                    break
        return tuple(out)

    def prompt_refresh_epoch(self, session_id: SessionId) -> int:
        if self._ctx.coordination_owner is not None:
            return self._physical_prompt_refresh().epoch(session_id)
        rec = self.get(session_id)
        if rec is None:
            return 0
        val = rec.model_config.get("_prompt_refresh_epoch")
        return int(val) if isinstance(val, int) and not isinstance(val, bool) else 0

    def count_with_stored_prompt(self) -> int:
        if self._ctx.coordination_owner is not None:
            return CatalogMetrics(self._ctx).stored_prompts()
        rows = self._fetch_all_raw({
            "profile_name": self._ctx.profile,
            "archived": "include",
            "include_hidden": "true",
            "include_children": "true",
            "include_subagents": "true",
        })
        return sum(1 for raw in rows if session_record(raw).system_prompt)

    def list_sessions(
        self,
        query: SessionQuery,
        window: SessionWindow = SessionWindow(limit=20),
        *,
        compact_rows: bool = False,
    ) -> tuple[SessionListEntry, ...]:
        if self._ctx.coordination_owner is not None:
            from .coordination_cp.catalog_listing import CatalogListing
            return CatalogListing(self._ctx).list(query, window, compact_rows)
        if window.limit == 0:
            return ()
        params: dict[str, Any] = {
            "profile_name": self._ctx.profile,
            "order": "created" if query.order is SessionOrder.STARTED_AT else "last_activity",
            "archived": "only" if query.archived_only else ("include" if query.include_archived else "exclude"),
            "include_hidden": _flag(query.include_hidden),
            "include_pinned": _flag(query.include_pinned),
            "include_children": _flag(query.include_children),
            "include_subagents": _flag(query.include_subagents),
            "sources": _csv(query.sources),
            "exclude_sources": _csv(query.exclude_sources),
            "cwd_prefix": query.cwd_prefix,
            "min_messages": query.min_message_count or None,
        }
        pushed_local_cs = _push_local_created_sources(
            params, query.exclude_sources, query.local_created_sources
        )
        has_client_filters = (not pushed_local_cs) or any(
            getattr(query, f) is not None
            for f in ("id_query", "search_text", "session_key", "workspace_key")
        )
        if not has_client_filters:
            rows: list[dict[str, Any]] = []
            seen: set[str] = set()
            offset = window.offset
            while True:
                size = _PAGE if window.limit is None else min(_PAGE, window.limit - len(rows))
                if size <= 0:
                    break
                page = self._page({**params, "limit": size, "offset": offset})
                fetched = [r for r in (page.get("sessions") or ()) if isinstance(r, dict)]
                for row in fetched:
                    if str(row.get("id")) not in seen:
                        seen.add(str(row.get("id")))
                        rows.append(row)
                offset += size
                if len(fetched) < size:
                    break
            return tuple(self._entry(row) for row in rows)

        # Client-side filtering for filters without a dedicated CP query parameter.
        all_rows = self._fetch_all_raw(params)
        id_needle = query.id_query.strip().lower() if query.id_query else None
        text_needle = query.search_text.strip().lower() if query.search_text else None
        local_set = set(query.local_created_sources) if query.local_created_sources is not None else None
        filtered: list[SessionListEntry] = []
        for raw in all_rows:
            entry = self._entry(raw)
            rec = entry.session
            if id_needle and id_needle not in str(rec.session_id).lower():
                continue
            if query.session_key is not None and rec.session_key != query.session_key:
                continue
            if local_set is not None and rec.source == "local" and rec.created_source not in local_set:
                continue
            if query.workspace_key is not None and not _matches_workspace(rec, query.workspace_key):
                continue
            if text_needle:
                haystack = f"{rec.title or ''}\n{entry.preview}\n{rec.session_id}".lower()
                if text_needle not in haystack:
                    continue
            filtered.append(entry)
        sliced = filtered[window.offset :] if window.limit is None else filtered[window.offset : window.offset + window.limit]
        return tuple(sliced)

    def search_sessions(
        self,
        *,
        sources: Optional[Sequence[str]] = None,
        workspace_key: Optional[str] = None,
        local_created_sources: Optional[Sequence[str]] = None,
        skip_launch_stubs: bool = False,
        window: SessionWindow = SessionWindow(limit=20),
    ) -> tuple[SessionRecencyEntry, ...]:
        if self._ctx.coordination_owner is not None:
            from .coordination_cp.catalog_runtime import RuntimeCatalog
            return RuntimeCatalog(self._ctx).search(sources, workspace_key, local_created_sources, skip_launch_stubs, window)
        entries = self.list_sessions(
            SessionQuery(
                sources=tuple(sources) if sources is not None else None,
                workspace_key=workspace_key,
                local_created_sources=tuple(local_created_sources) if local_created_sources is not None else None,
                include_archived=True,
                include_children=True,
                include_subagents=True,
                order=SessionOrder.LAST_ACTIVE,
                min_message_count=1 if skip_launch_stubs else 0,
            ),
            window=window,
        )
        return tuple(SessionRecencyEntry(session=e.session, last_active=e.last_active) for e in entries)

    def search_by_id(
        self,
        text: str,
        *,
        limit: int = 20,
        include_archived: bool = True,
        sources: Optional[Sequence[str]] = None,
        exclude_sources: Sequence[str] = (),
    ) -> tuple[SessionListEntry, ...]:
        needle = (text or "").strip()
        if not needle or limit <= 0:
            return ()
        out = self._ctx.transport.request(
            "GET",
            "/v1/sessions/search",
            query={
                "q": needle,
                "profile_name": self._ctx.profile,
                "sources": _csv(sources),
                "exclude_sources": _csv(exclude_sources),
                "include_children": "true",
                "include_subagents": "true",
                "limit": min(100, max(limit * 2, 20)),
            },
            entity="search",
        )
        needle_low = needle.lower()
        ranked: list[tuple[int, float, SessionListEntry]] = []
        seen: set[str] = set()
        for raw in (out or {}).get("results") or ():
            if not isinstance(raw, dict):
                continue
            sid = str(raw.get("id") or raw.get("session_id") or "")
            if not sid or sid in seen:
                continue
            if needle_low not in sid.lower():
                continue
            if not include_archived and raw.get("archived"):
                continue
            seen.add(sid)
            entry = self._entry({**raw, "id": sid})
            sid_low = sid.lower()
            tier = 0 if sid_low == needle_low else (1 if sid_low.startswith(needle_low) else 2)
            ranked.append((tier, -(entry.last_active or 0.0), entry))
        ranked.sort(key=lambda item: (item[0], item[1]))
        return tuple(item[2] for item in ranked[:limit])

    def summary(self, session_id: SessionId, *, compact_rows: bool = False) -> Optional[SessionListEntry]:
        if self._ctx.coordination_owner is not None:
            from .coordination_cp.catalog_listing import CatalogListing
            return CatalogListing(self._ctx).summary(session_id, compact_rows)
        found = self._fetch(session_id)
        return self._entry(found[0]) if found else None

    def list_row(self, session_id: SessionId) -> Optional[SessionListRow]:
        if self._ctx.coordination_owner is not None:
            return SessionRecords(self._ctx, session_id).list_row(session_id)
        rec = self.get(session_id)
        if rec is None:
            return None
        return SessionListRow(
            session_id=rec.session_id,
            source=rec.source,
            title=rec.title,
            started_at=rec.started_at,
            ended_at=rec.ended_at,
            message_count=rec.message_count,
            model=rec.model,
            hidden=rec.hidden,
            archived=rec.archived,
        )

    def last_active(self, session_id: SessionId) -> Optional[float]:
        if self._ctx.coordination_owner is not None:
            from .coordination_cp.catalog_selectors import CatalogSelectors
            return CatalogSelectors(self._ctx).last_active(session_id)
        rec = self.get(session_id)
        if rec is None:
            return None
        return rec.last_activity_at if rec.last_activity_at is not None else rec.started_at

    def list_sessions_with_count(
        self,
        query: SessionQuery,
        count_query: SessionCountQuery,
        window: SessionWindow = SessionWindow(limit=20),
        *,
        compact_rows: bool = False,
    ) -> tuple[tuple[SessionListEntry, ...], int]:
        """Compute a display page and total from one request-local catalogue.

        Keep the count query explicit: display totals intentionally need not
        match the page's hidden/search/pinned filters or pagination. The
        observation is never retained on this repository or shared with another
        call. Selected records still pass the usual bounded-source validation.
        """
        if self._ctx.coordination_owner is not None:
            from .coordination_cp.catalog_listing import CatalogListing

            listing = CatalogListing(self._ctx)
            entries = listing.list(query, window, compact_rows)
            return entries, listing.counts.count(count_query)
        return (
            self.list_sessions(query, window, compact_rows=compact_rows),
            self.count_sessions(count_query),
        )

    def count_sessions(self, query: SessionCountQuery = SessionCountQuery()) -> int:
        if self._ctx.coordination_owner is not None:
            from .coordination_cp.catalog_listing import CatalogListing

            # A display total needs the same bounded predicate observations as
            # its listing, not whole original records/prompts or exact-source
            # readiness (which deliberately refuses legacy/mixed owners).
            return CatalogListing(self._ctx).counts.count(query)
        params: dict[str, Any] = {
            "profile_name": self._ctx.profile,
            "archived": "only" if query.archived_only else ("include" if query.include_archived else "exclude"),
            "include_children": _flag(not query.exclude_children),
            "include_subagents": _flag(query.include_subagents),
            "sources": _csv(query.sources),
            "exclude_sources": _csv(query.exclude_sources),
            "cwd_prefix": query.cwd_prefix,
            "min_messages": query.min_message_count or None,
        }
        if _push_local_created_sources(
            params, query.exclude_sources, query.local_created_sources
        ):
            page = self._page({**params, "limit": 0})
            return int(page.get("total") or 0)
        local_set = set(query.local_created_sources or ())
        rows = self._fetch_all_raw(params)
        return sum(
            1
            for raw in rows
            if (rec := session_record(raw)).source != "local" or rec.created_source in local_set
        )

    def count_at_least(self, minimum: int = 1) -> bool:
        if self._ctx.coordination_owner is not None:
            return CatalogMetrics(self._ctx).at_least(minimum)
        if minimum <= 0:
            return True
        page = self._page({
            "profile_name": self._ctx.profile,
            "limit": 0,
            "archived": "include",
            "include_hidden": "true",
            "include_children": "true",
            "include_subagents": "true",
        })
        return int(page.get("total") or 0) >= minimum

    def count_by_source(
        self, *, include_archived: bool = False, archived_only: bool = False, exclude_children: bool = False
    ) -> Mapping[str, int]:
        if self._ctx.coordination_owner is not None:
            return CatalogCounts(self._ctx).by_source(include_archived=include_archived,
                archived_only=archived_only, exclude_children=exclude_children)
        rows = self._fetch_all_raw({
            "profile_name": self._ctx.profile,
            "archived": "only" if archived_only else ("include" if include_archived else "exclude"),
            "include_children": _flag(not exclude_children),
            "include_subagents": "true",
        })
        counts: dict[str, int] = {}
        for raw in rows:
            src = str(raw.get("source") or "").strip() or "cli"
            counts[src] = counts.get(src, 0) + 1
        return dict(sorted(counts.items(), key=lambda kv: (-kv[1], kv[0])))

    def count_empty(self) -> int:
        if self._ctx.coordination_owner is not None:
            return CatalogMetrics(self._ctx).empty_count()
        out = self._ctx.transport.request(
            "GET",
            "/v1/sessions/empty/count",
            query={"profile_name": self._ctx.profile},
        )
        return int((out or {}).get("count") or 0)

    def is_empty_candidate(self, session_id: SessionId) -> bool:
        if self._ctx.coordination_owner is not None:
            return CatalogMetrics(self._ctx).empty_candidate(session_id)
        rec = self.get(session_id)
        if rec is None or rec.title or rec.message_count > 0:
            return False
        children = self._page({
            "profile_name": self._ctx.profile,
            "parent_session_id": str(session_id),
            "archived": "include",
            "include_hidden": "true",
            "include_children": "true",
            "include_subagents": "true",
            "limit": 1,
        }).get("sessions") or ()
        return len(children) == 0

    def delete_targets(self, session_id: SessionId) -> tuple[SessionId, ...]:
        from ._lineage import AuroraLineage

        found = self._fetch(session_id)
        if found is None:
            return ()
        delegates = AuroraLineage(self._ctx).delegate_descendant_ids(session_id)
        targets = [session_id] + sorted(s for s in set(found[1]) | set(delegates) if s != session_id)
        return tuple(targets)

    def declared_scope_identity(self, session_id: SessionId) -> DeclaredScopeIdentity:
        if self._ctx.coordination_owner is not None:
            return SessionIdentity(self._ctx, session_id).declared(session_id)
        rec = self.get(session_id)
        if rec is None:
            return DeclaredScopeIdentity(is_fork_child=False, source="")
        is_fork = rec.source == "tool" or (
            rec.parent_session_id is not None
            and rec.lineage_kind in (SessionLineageKind.BRANCH, SessionLineageKind.DELEGATE)
            and rec.lineage_origin_id == rec.parent_session_id
        )
        return DeclaredScopeIdentity(is_fork_child=is_fork, source=rec.source.strip())

    def is_kanban_owned(self, session_id: SessionId) -> bool:
        if self._ctx.coordination_owner is not None:
            return SessionIdentity(self._ctx, session_id).kanban_owned(session_id)
        from ._lineage import AuroraLineage

        for sid in AuroraLineage(self._ctx).resume_lineage_ids(session_id):
            rec = self.get(sid)
            if rec is not None and (rec.source == "kanban" or rec.created_source == "kanban"):
                return True
        return False

    def descendants(self, session_id: SessionId) -> tuple[SessionEdge, ...]:
        from ._lineage import AuroraLineage, _is_card_working_record, _is_card_working_session_id

        found = self._fetch(session_id)
        if found is None:
            return ()
        chain = AuroraLineage(self._ctx).chain(session_id)
        allow_card = _is_card_working_session_id(session_id)
        edges: list[SessionEdge] = []
        for sid in chain:
            if sid != session_id and not allow_card and _is_card_working_session_id(sid):
                break
            rec = self.get(sid)
            if rec is not None:
                if sid != session_id and not allow_card and _is_card_working_record(rec):
                    break
                edges.append(
                    SessionEdge(
                        session_id=rec.session_id,
                        parent_session_id=rec.parent_session_id,
                        started_at=rec.started_at,
                    )
                )
        return tuple(edges)

    def distinct_session_cwds(self, *, include_archived: bool = False) -> tuple[SessionCwdUsage, ...]:
        if self._ctx.coordination_owner is not None:
            return CatalogMetrics(self._ctx).cwds(include_archived)
        out = self._ctx.transport.request(
            "GET",
            "/v1/sessions/cwds",
            query={
                "profile_name": self._ctx.profile,
                "include_archived": _flag(include_archived),
                **self._owner_query(),
            },
        )
        return tuple(
            SessionCwdUsage(
                cwd=str(item["cwd"]),
                sessions=int(item.get("sessions") or 0),
                last_active=float(item.get("last_active") or 0.0),
            )
            for item in ((out or {}).get("cwds") or ())
            if isinstance(item, dict) and item.get("cwd")
        )

    def list_cron_job_runs(
        self, job_id: str, window: SessionWindow = SessionWindow(limit=20)
    ) -> tuple[CronRunEntry, ...]:
        if self._ctx.coordination_owner is not None:
            from .coordination_cp.catalog_runtime import RuntimeCatalog
            return RuntimeCatalog(self._ctx).cron(job_id, window)
        if window.limit == 0 or not job_id:
            return ()
        rows = self._fetch_all_raw({
            "profile_name": self._ctx.profile,
            "sources": "cron",
            "order": "created",
            "archived": "include",
            "include_hidden": "true",
            "include_children": "true",
            "include_subagents": "true",
        })
        matched: list[CronRunEntry] = []
        for raw in rows:
            entry = self._entry(raw)
            sid = entry.session.session_id
            identity = self._cron_identity_from_record(entry.session)
            if identity is None:
                identity = self.cron_run_identity(sid)
            if identity is not None and identity.cron_job_id == job_id:
                matched.append(
                    CronRunEntry(
                        entry=entry,
                        cron_job_id=identity.cron_job_id,
                        cron_execution_id=identity.cron_execution_id,
                    )
                )
        sliced = matched[window.offset :] if window.limit is None else matched[window.offset : window.offset + window.limit]
        return tuple(sliced)

    @staticmethod
    def _cron_identity_from_record(rec: SessionRecord) -> Optional[CronRunIdentity]:
        legacy = legacy_cron_run_job(str(rec.session_id))
        if legacy is not None:
            return CronRunIdentity(cron_job_id=legacy, cron_execution_id=None)
        job = rec.model_config.get("cron_job_id")
        if isinstance(job, str) and job:
            ex = rec.model_config.get("cron_execution_id")
            return CronRunIdentity(cron_job_id=job, cron_execution_id=str(ex) if ex else None)
        return None

    def cron_run_identity(self, session_id: SessionId) -> Optional[CronRunIdentity]:
        if self._ctx.coordination_owner is not None:
            from .coordination_cp.catalog_runtime import RuntimeCatalog
            return RuntimeCatalog(self._ctx).identity(session_id)
        legacy = legacy_cron_run_job(str(session_id))
        if legacy is not None:
            return CronRunIdentity(cron_job_id=legacy, cron_execution_id=None)
        rec = self.get(session_id)
        if rec is not None:
            from_rec = self._cron_identity_from_record(rec)
            if from_rec is not None:
                return from_rec
        from ._admissions import AuroraAdmissions

        for adm in AuroraAdmissions(self._ctx).list(session_id=str(session_id), pending_only=False):
            if adm.principal_id != CRON_PRINCIPAL_ID:
                continue
            parsed = cron_run_from_request(adm.request_id)
            if parsed is not None:
                return CronRunIdentity(cron_job_id=parsed[0], cron_execution_id=parsed[1])
        return None

    def lifecycle_statuses(self, session_ids: Sequence[SessionId]) -> Mapping[SessionId, SessionLifecycleStatus]:
        from ._messages import AuroraMessages

        msgs = AuroraMessages(self._ctx)
        result: dict[SessionId, SessionLifecycleStatus] = {}
        for sid in dict.fromkeys(s for s in session_ids if s):
            tail = msgs.read_transcript(sid, TranscriptRead(view=TranscriptView.ACTIVE, latest=True, limit=1))
            if not tail:
                result[sid] = SessionLifecycleStatus.EMPTY
            else:
                last = tail[-1]
                if last.finish_reason in ERROR_FINISH_REASONS:
                    result[sid] = SessionLifecycleStatus.ERROR
                elif last.role == "assistant" and not last.tool_calls:
                    result[sid] = SessionLifecycleStatus.COMPLETE
                else:
                    result[sid] = SessionLifecycleStatus.INTERRUPTED
        return result

    def list_gateway_sessions(
        self, *, platform: Optional[str] = None, active_only: bool = True
    ) -> tuple[SessionRecencyEntry, ...]:
        if self._ctx.coordination_owner is not None:
            from .coordination_cp.catalog_selectors import CatalogSelectors
            return CatalogSelectors(self._ctx).gateway(platform, active_only)
        rows = self._fetch_all_raw({
            "profile_name": self._ctx.profile,
            "order": "last_activity",
            "archived": "include",
            "include_hidden": "true",
            "include_children": "true",
            "include_subagents": "true",
        })
        plat = platform.lower() if platform else None
        by_key: dict[str, SessionRecencyEntry] = {}
        for raw in rows:
            entry = self._entry(raw)
            rec = entry.session
            if not rec.session_key:
                continue
            if plat and rec.source.lower() != plat:
                continue
            if active_only and rec.ended_at is not None:
                continue
            prev = by_key.get(rec.session_key)
            if prev is None or rec.started_at > prev.session.started_at:
                by_key[rec.session_key] = SessionRecencyEntry(session=rec, last_active=entry.last_active)
        result = sorted(by_key.values(), key=lambda e: e.last_active or 0.0, reverse=True)
        return tuple(result)

    def list_recent_sessions(self, query: RecentBrowseQuery) -> tuple[RecentSessionEntry, ...]:
        entries = self.list_sessions(
            SessionQuery(
                exclude_sources=query.exclude_sources,
                order=SessionOrder.LAST_ACTIVE,
                include_archived=False,
            ),
            SessionWindow(limit=query.limit),
        )
        return tuple(
            RecentSessionEntry(
                session_id=e.session.session_id,
                source=e.session.source,
                model=e.session.model,
                title=e.session.title,
                started_at=e.session.started_at,
                ended_at=e.session.ended_at,
                end_reason=e.session.end_reason,
                message_count=e.session.message_count,
                tool_call_count=e.session.tool_call_count,
                last_active=e.last_active,
                preview=e.preview,
                lineage_root_id=e.lineage_root_id,
                unread=e.unread,
            )
            for e in entries
        )

    def roster_sessions(self, *, owner_user_id: Optional[str], owner: OwnerRule | None) -> RosterSessions:
        canonical: Optional[RosterSession] = None
        last_local: Optional[RosterSession] = None
        worker: Optional[RosterWorker] = None
        entries = self.list_sessions(
            SessionQuery(order=SessionOrder.LAST_ACTIVE, include_archived=False, include_hidden=True),
            SessionWindow(limit=200),
        )
        for e in entries:
            rec = e.session
            active = float(e.last_active or rec.started_at)
            if canonical is None and rec.title == CANONICAL_BOT_CHAT_TITLE:
                if owner_user_id is None or rec.user_id == owner_user_id:
                    canonical = RosterSession(
                        id=rec.session_id,
                        resolved_id=rec.session_id,
                        title=rec.title or "",
                        root_title=rec.title or "",
                        preview=e.preview[:80],
                        started_at=rec.started_at,
                        last_active=active,
                        message_count=rec.message_count,
                    )
            if last_local is None and not rec.hidden and rec.source in ("local", "gui", "desktop", "cli", "tui"):
                if owner_user_id is None or rec.user_id == owner_user_id:
                    last_local = RosterSession(
                        id=rec.session_id,
                        resolved_id=rec.session_id,
                        title=rec.title or "",
                        root_title=rec.title or "",
                        preview=e.preview[:80],
                        started_at=rec.started_at,
                        last_active=active,
                        message_count=rec.message_count,
                    )
            if worker is None and rec.source in ("kanban", "cron", "subagent"):
                worker = RosterWorker(
                    id=rec.session_id,
                    source=rec.source,
                    title=rec.title or "",
                    last_active=active,
                )
        return RosterSessions(canonical_session=canonical, last_session=last_local, worker_session=worker)

    def live_listing_facts(self, session_ids: Sequence[SessionId]) -> LiveListingFacts:
        if self._ctx.coordination_owner is not None:
            from .coordination_cp.catalog_runtime import RuntimeCatalog
            return RuntimeCatalog(self._ctx).live(session_ids)
        from ._admissions import AuroraAdmissions

        rows: dict[SessionId, LiveListingRow] = {}
        pending: dict[SessionId, tuple[PendingAdmissionRef, ...]] = {}
        admissions = AuroraAdmissions(self._ctx)
        for sid in dict.fromkeys(s for s in session_ids if s):
            rec = self.get(sid)
            if rec is None:
                continue
            rows[sid] = LiveListingRow(
                id=rec.session_id,
                source=rec.source,
                title=rec.title,
                started_at=rec.started_at,
                ended_at=rec.ended_at,
                message_count=rec.message_count,
                model=rec.model,
                hidden=rec.hidden,
                archived=rec.archived,
                runtime_revision=rec.runtime_revision,
                runtime_generation=rec.runtime_generation,
                target_ended_at=rec.ended_at,
                last_activity_at=rec.last_activity_at,
                last_activity_description=rec.last_activity_description,
                active_turn_state=getattr(rec, "active_turn_state", None),
            )
            pend = admissions.list(session_id=str(sid), pending_only=True)
            if pend:
                pending[sid] = tuple(
                    PendingAdmissionRef(admission_id=p.admission_id, seq=p.seq, status=p.status.value) for p in pend
                )
        return LiveListingFacts(rows=rows, pending=pending)

    def sessions_in_workspace(self, session_ids: Sequence[SessionId], workspace: str) -> frozenset[SessionId]:
        if self._ctx.coordination_owner is not None:
            from .coordination_cp.catalog_picker import CatalogPicker
            return CatalogPicker(self._ctx).workspace(session_ids, workspace)
        matched: set[SessionId] = set()
        for sid in dict.fromkeys(s for s in session_ids if s):
            rec = self.get(sid)
            if rec is not None and _matches_workspace(rec, workspace):
                matched.add(sid)
        return frozenset(matched)

    def subagent_session_ids(self, subagent_id: str, marker_key: str) -> tuple[SessionId, ...]:
        rows = self._fetch_all_raw({
            "profile_name": self._ctx.profile,
            "sources": "subagent",
            "order": "created",
            "archived": "include",
            "include_hidden": "true",
            "include_children": "true",
            "include_subagents": "true",
        })
        return tuple(
            rec.session_id
            for raw in rows
            if (rec := session_record(raw)).model_config.get(marker_key) == subagent_id
        )

    def first_session_started_at(self) -> Optional[float]:
        if self._ctx.coordination_owner is not None:
            return CatalogMetrics(self._ctx).first_started()
        rows = self._fetch_all_raw({
            "profile_name": self._ctx.profile,
            "order": "created",
            "archived": "include",
            "include_hidden": "true",
            "include_children": "true",
            "include_subagents": "true",
        })
        if not rows:
            return None
        return min(session_record(r).started_at for r in rows)

    def longest_session_id(self) -> Optional[SessionId]:
        if self._ctx.coordination_owner is not None:
            return CatalogMetrics(self._ctx).longest()
        rows = self._fetch_all_raw({
            "profile_name": self._ctx.profile,
            "archived": "include",
            "include_hidden": "true",
            "include_children": "true",
            "include_subagents": "true",
        })
        if not rows:
            return None
        best = max(rows, key=lambda r: int(r.get("message_count") or 0))
        return SessionId(str(best["id"]))

    def picker_session_facts(
        self, root_ids: Sequence[SessionId], segment_ids: Sequence[SessionId], reply_ids: Sequence[SessionId]
    ) -> PickerFacts:
        if self._ctx.coordination_owner is not None:
            from .coordination_cp.catalog_picker import CatalogPicker
            return CatalogPicker(self._ctx).facts(root_ids, segment_ids, reply_ids)
        from ._messages import AuroraMessages

        roots: dict[SessionId, PickerRoot] = {}
        segments: dict[SessionId, PickerSegment] = {}
        last_replies: dict[SessionId, Optional[str]] = {}
        for sid in dict.fromkeys(s for s in root_ids if s):
            rec = self.get(sid)
            if rec is not None:
                roots[sid] = PickerRoot(cwd=rec.cwd, git_repo_root=rec.git_repo_root)
        for sid in dict.fromkeys(s for s in segment_ids if s):
            entry = self.summary(sid)
            if entry is not None:
                segments[sid] = PickerSegment(
                    preview=entry.preview,
                    git_branch=entry.session.git_branch,
                    pinned=entry.session.pinned,
                    last_active=entry.last_active,
                )
        msgs = AuroraMessages(self._ctx)
        for sid in dict.fromkeys(s for s in reply_ids if s):
            tail = msgs.read_transcript(sid, TranscriptRead(view=TranscriptView.DISPLAY, latest=True, limit=20))
            reply_text: Optional[str] = None
            for row in reversed(tail):
                if row.role == "assistant" and row.display_kind != "hidden" and isinstance(row.content, str) and row.content.strip():
                    reply_text = " ".join(row.content.split()).strip()[:200]
                    break
            last_replies[sid] = reply_text
        return PickerFacts(roots=roots, segments=segments, last_replies=last_replies)

    def list_skill_scaffolded_sessions(self, *, limit: int = 200) -> tuple[SkillScaffoldedSession, ...]:
        if self._ctx.coordination_owner is not None:
            from .coordination_cp.catalog_picker import CatalogPicker
            return CatalogPicker(self._ctx).scaffolds(limit)
        return ()

    def list_unlinked_telegram_sessions(
        self, *, user_id: str, profile_name: Optional[str] = None, limit: int = 10
    ) -> tuple[SessionFacetEntry, ...]:
        if limit <= 0:
            return ()
        entries = self.list_sessions(
            SessionQuery(sources=("telegram",), order=SessionOrder.LAST_ACTIVE, include_archived=False),
            SessionWindow(limit=max(limit * 4, 40)),
        )
        matched = [
            SessionFacetEntry(session=e.session, last_active=e.last_active, preview=e.preview)
            for e in entries
            if e.session.user_id == user_id
        ]
        return tuple(matched[:limit])

    # ── writes ──

    def create(self, spec: NewSession) -> SessionId:
        ctx: Context = self._ctx
        ctx.require_writable()
        if spec.profile_name is not None and spec.profile_name != ctx.profile:
            raise AuthorityRefusal("permission_denied", detail="session profile differs from handle scope")
        if self._creation_context.coordination_owner is not None:
            from .coordination_cp.materialization import create

            return create(self._creation_context, spec)
        existing = ctx.transport.request("GET", f"/v1/sessions/{quote(spec.session_id)}")
        row = (existing or {}).get("session")
        if isinstance(row, dict) and str(row.get("id")) == str(spec.session_id):
            if row.get("profile_name") != ctx.profile:
                raise AuthorityRefusal("permission_denied", detail="session belongs to another profile")
        ctx.transport.request(
            "PUT",
            f"/v1/sessions/{quote(spec.session_id)}",
            body=new_session_body(spec, ctx.profile),
            entity_id=str(spec.session_id),
        )
        _record_session_profile(ctx, str(spec.session_id), ctx.profile)
        ctx.sync_pending_turn_lease(spec.session_id)
        return spec.session_id

    def create_exclusive(
        self,
        session_id: SessionId,
        *,
        source: str,
        model: Optional[str] = None,
        model_config: Optional[Mapping[str, JsonValue]] = None,
        system_prompt: Optional[str] = None,
        title: Optional[str] = None,
    ) -> SessionRecord:
        ctx: Context = self._ctx
        ctx.require_writable()
        clean_title = sanitize_title(title)
        existing = self.get(session_id)
        if existing is not None:
            raise SessionExists(existing)
        if clean_title:
            holder = self.title_holder(clean_title, excluding=session_id)
            if holder is not None:
                raise TitleConflict(clean_title, holder)
        body: dict[str, Any] = {
            "source": source,
            "profile_name": ctx.profile,
            "model": model,
            "title": clean_title,
            "metadata": {
                k: v
                for k, v in {
                    "model_config": dict(model_config) if model_config else None,
                    "system_prompt": system_prompt,
                }.items()
                if v is not None
            },
        }
        out = ctx.transport.request(
            "PUT",
            f"/v1/sessions/{quote(session_id)}",
            body={k: v for k, v in body.items() if v is not None},
            entity_id=str(session_id),
        )
        _record_session_profile(ctx, str(session_id), ctx.profile)
        ctx.sync_pending_turn_lease(session_id)
        return session_record((out or {}).get("session") or {"id": str(session_id), "source": source})

    def end(self, session_id: SessionId, reason: str) -> None:
        self._ctx.require_writable()
        lifecycle(self._creation_context, session_id, {"operation": "end", "end_reason": reason})

    def reopen(self, session_id: SessionId) -> None:
        ctx: Context = self._ctx
        ctx.require_writable()
        found = self._fetch(session_id)
        if found is None:
            return
        rec = session_record(found[0])
        ctx.transport.request(
            "PUT",
            f"/v1/sessions/{quote(session_id)}",
            body={"clear_ended_at": True, "metadata": {"end_reason": None}},
            entity_id=str(session_id),
        )
        if rec.archived and rec.auto_archived:
            for member in found[1]:
                self._patch(member, {"archived": False, "metadata": {"auto_archived": False}})

    def retire_undrained_queue_rows(self, session_id: SessionId) -> int:
        if self._ctx.coordination_owner is not None:
            from .coordination_cp.queue_retire import retire
            return retire(self._ctx, session_id)
        self._ctx.require_writable()
        return 0

    def promote_to_reset(self, session_id: SessionId, reason: str = END_REASON_SESSION_RESET) -> bool:
        if not session_id:
            return False
        self._ctx.require_writable()
        rec = self.get(session_id)
        if rec is None:
            return False
        if rec.ended_at is not None and rec.end_reason not in RECOVERABLE_END_REASONS:
            return False
        self._ctx.transport.request(
            "PUT",
            f"/v1/sessions/{quote(session_id)}",
            body={"ended_at": time.time(), "metadata": {"end_reason": reason}},
            entity_id=str(session_id),
        )
        return True

    def reopen_if_explicitly_closed(
        self, session_id: SessionId, *, provenance: str, patience_s: Optional[float] = None
    ) -> Optional[str]:
        if self._ctx.coordination_owner is not None:
            from .coordination_cp.session_reopen import reopen
            return reopen(self._ctx, session_id, provenance=provenance)
        from ._lineage import AuroraLineage

        self._ctx.require_writable()
        rec = self.get(session_id)
        if rec is None or rec.ended_at is None or not is_explicit_close_reason(rec.end_reason):
            return None
        if AuroraLineage(self._ctx).tip(session_id) != session_id:
            return None
        old_reason = rec.end_reason
        self._ctx.transport.request(
            "PUT",
            f"/v1/sessions/{quote(session_id)}",
            body={"clear_ended_at": True, "metadata": {"end_reason": None}},
            entity_id=str(session_id),
        )
        return old_reason

    def set_title(self, session_id: SessionId, title: Optional[str]) -> bool:
        self._ctx.require_writable()
        if self._ctx.coordination_owner is not None:
            from .coordination_cp.title_write import change
            return change(self._ctx, session_id, 'title', title)
        clean = sanitize_title(title)
        found = self._fetch(session_id)
        if found is None:
            return False
        record = session_record(found[0])
        if record.hidden and record.title == CANONICAL_BOT_CHAT_TITLE:
            raise CanonicalTitleLocked(session_id)
        if clean:
            holders = self._page({
                "profile_name": self._ctx.profile,
                "title": clean,
                "archived": "include",
                "include_hidden": "true",
                "include_children": "true",
                "include_subagents": "true",
                "limit": 5,
            }).get("sessions") or ()
            for row in holders:
                if isinstance(row, dict) and SessionId(str(row.get("id"))) not in found[1]:
                    raise TitleConflict(clean, SessionId(str(row["id"])))
        self._patch(session_id, {"title": clean or "", "metadata": {"title_source": "user" if clean else None}})
        return (clean or None) != record.title

    def set_auto_title(self, session_id: SessionId, title: str, *, source: TitleSource) -> bool:
        self._ctx.require_writable()
        if self._ctx.coordination_owner is not None:
            from .coordination_cp.title_write import change
            return change(self._ctx, session_id, 'auto', title, source)
        if source is TitleSource.USER:
            raise ValueError("set_auto_title refuses TitleSource.USER")
        clean = sanitize_title(title)
        if not clean:
            return False
        found = self._fetch(session_id)
        if found is None:
            return False
        rec = session_record(found[0])
        if rec.hidden and rec.title == CANONICAL_BOT_CHAT_TITLE:
            return False
        if rec.title and rec.title_source is not None:
            if _TITLE_PROVENANCE_RANK.get(rec.title_source, 0) >= _TITLE_PROVENANCE_RANK.get(source, 0):
                return False
        holder = self.title_holder(clean, excluding=session_id)
        if holder is not None and holder not in found[1]:
            raise TitleConflict(clean, holder)
        self._patch(session_id, {"title": clean, "metadata": {"title_source": source.value}})
        return True

    def set_title_source(self, session_id: SessionId, source: TitleSource) -> bool:
        self._ctx.require_writable()
        if self._ctx.coordination_owner is not None:
            from .coordination_cp.title_write import change
            return change(self._ctx, session_id, 'source', source=source)
        rec = self.get(session_id)
        if rec is None or not rec.title:
            return False
        return self._patch(session_id, {"metadata": {"title_source": source.value}})

    def retitle_canonical_bot_chat(self, session_id: SessionId, title: str) -> bool:
        self._ctx.require_writable()
        if self._ctx.coordination_owner is not None:
            from .coordination_cp.title_write import change
            return change(self._ctx, session_id, 'retitle', title)
        clean = sanitize_title(title)
        if not clean:
            return False
        rec = self.get(session_id)
        if rec is None or rec.title != CANONICAL_BOT_CHAT_TITLE:
            return False
        return self._patch(session_id, {"title": clean, "hidden": False, "metadata": {"title_source": "user"}})

    def replace_session_config(self, session_id: SessionId, command: ReplaceSessionConfig) -> None:
        self._ctx.require_writable()
        if self._ctx.coordination_owner is not None:
            self._ctx.flush_usage_for_read()
            config_state(self._ctx, session_id, {'operation':'replace',
                'config_json':json.dumps(dict(command.model_config)), 'model':command.model})
            return
        if self._fetch(session_id) is None:
            return
        body: dict[str, Any] = {"metadata": {"model_config": dict(command.model_config)}}
        if command.model is not None:
            body["model"] = command.model
        self._patch(session_id, body)

    def patch_model_config(self, session_id: SessionId, patch: Mapping[str, Optional[JsonValue]]) -> None:
        self._ctx.require_writable()
        if not session_id or not patch:
            return
        if self._ctx.coordination_owner is not None:
            config_state(self._ctx, session_id, {'operation':'patch','config_json':json.dumps(dict(patch))})
            return
        found = self._fetch(session_id)
        if found is None:
            return
        rec = session_record(found[0])
        merged: dict[str, Any] = dict(rec.model_config)
        for key, value in patch.items():
            if value is None:
                merged.pop(key, None)
            else:
                merged[key] = value
        self._patch(session_id, {"metadata": {"model_config": merged}})

    def patch_model_config_at_tip(
        self, session_id: SessionId, patch: Mapping[str, Optional[JsonValue]]
    ) -> SessionId:
        from ._lineage import AuroraLineage

        self._ctx.require_writable()
        if not session_id or not patch:
            return session_id
        tip = AuroraLineage(self._ctx).tip(session_id)
        self.patch_model_config(tip, patch)
        return tip

    def update_model(
        self,
        session_id: SessionId,
        model: str,
        provider: Optional[str] = None,
        *,
        base_url: Optional[str] = None,
        api_mode: Optional[str] = None,
    ) -> None:
        self._ctx.require_writable()
        if self._ctx.coordination_owner is not None:
            self._ctx.flush_usage_for_read()
            config_state(self._ctx, session_id, {'operation':'model','model':model,
                'provider':provider,'base_url':base_url,'api_mode':api_mode})
            return
        found = self._fetch(session_id)
        if found is None:
            return
        rec = session_record(found[0])
        has_route = provider is not None or base_url is not None or api_mode is not None
        has_lock = RUNTIME_LOCK_KEY in rec.model_config
        if not has_route and not has_lock:
            self._patch(session_id, {"model": model})
            return
        config: dict[str, Any] = dict(rec.model_config)
        config.pop(RUNTIME_LOCK_KEY, None)
        meta_patch: dict[str, Any] = {}
        if has_route:
            if provider is not None:
                config["provider"] = provider
                meta_patch["billing_provider"] = provider
                meta_patch["model_provider"] = provider
            if base_url is not None:
                config["base_url"] = base_url
                meta_patch["billing_base_url"] = base_url
            if api_mode is not None:
                config["api_mode"] = api_mode
                meta_patch["billing_mode"] = api_mode
            gw_rt: dict[str, Any] = {"model": model}
            if provider is not None:
                gw_rt["provider"] = provider
            if base_url is not None:
                gw_rt["base_url"] = base_url
            if api_mode is not None:
                gw_rt["api_mode"] = api_mode
            config["gateway_runtime"] = gw_rt
        meta_patch["model_config"] = config
        self._patch(session_id, {"model": model, "metadata": meta_patch})

    def set_runtime_lock(self, session_id: SessionId, lock: RuntimeLock) -> None:
        self._ctx.require_writable()
        if self._ctx.coordination_owner is not None:
            config_state(self._ctx, session_id, {'operation':'lock', 'model':lock.model,
                'config_json':json.dumps({**lock.as_mapping(),'updated_at':time.time()})})
            return
        found = self._fetch(session_id)
        if found is None:
            return
        rec = session_record(found[0])
        config = dict(rec.model_config)
        config[RUNTIME_LOCK_KEY] = {**lock.as_mapping(), "updated_at": time.time()}
        body: dict[str, Any] = {"metadata": {"model_config": config}}
        if lock.model is not None:
            body["model"] = lock.model
        self._patch(session_id, body)

    def set_yolo(self, session_id: SessionId, enabled: bool) -> None:
        self.patch_model_config(session_id, {YOLO_KEY: bool(enabled)})

    def update_system_prompt(self, session_id: SessionId, system_prompt: Optional[str]) -> None:
        self._ctx.require_writable()
        if self._ctx.coordination_owner is not None:
            from .coordination_cp.prompt_write import change
            return change(self._ctx, session_id, 'system_prompt', system_prompt)
        if self._fetch(session_id) is None:
            return
        self._patch(session_id, {"metadata": {"system_prompt": system_prompt}})

    def request_prompt_refresh(self, session_id: Optional[SessionId] = None) -> int:
        self._ctx.require_writable()
        if self._ctx.coordination_owner is not None:
            return self._physical_prompt_refresh().request(session_id)
        epoch_val = int(time.time())
        if session_id is not None and self._fetch(session_id) is not None:
            self.patch_model_config(session_id, {"_prompt_refresh_epoch": epoch_val})
        return epoch_val

    def _physical_prompt_refresh(self) -> PromptRefresh:
        owner = self._ctx.coordination_owner
        if owner is None:
            raise AuthorityRefusal('storage_unavailable')
        return PromptRefresh(GraphTransaction(CoordinationClient(self._ctx.transport, owner),
                                             read_only=self._ctx.read_only))

    def update_tool_pin(self, session_id: SessionId, tool_pin: Optional[JsonValue]) -> None:
        self._ctx.require_writable()
        if self._ctx.coordination_owner is not None:
            from .coordination_cp.prompt_write import change
            return change(self._ctx, session_id, 'tool_pin', tool_pin)
        if self._fetch(session_id) is None:
            return
        self._patch(session_id, {"metadata": {"tool_pin": tool_pin}})

    def update_cwd(
        self,
        session_id: SessionId,
        cwd: str,
        git_branch: Optional[str] = None,
        git_repo_root: Optional[str] = None,
        *,
        replace_git_meta: bool = False,
    ) -> Optional[int]:
        self._ctx.require_writable()
        if not session_id or not cwd:
            return None
        if self._creation_context.coordination_owner is not None:
            from .coordination_cp.session_observations import cwd as claim_cwd
            return claim_cwd(self._creation_context, session_id, cwd, git_branch, git_repo_root, replace_git_meta)
        body: dict[str, Any] = {"operation": "cwd", "cwd": cwd, "replace_git_meta": replace_git_meta}
        if git_branch is not None:
            body["git_branch"] = git_branch
        if git_repo_root is not None:
            body["git_repo_root"] = git_repo_root
        out = lifecycle(self._ctx, session_id, body)
        if not out or not out.get("updated"):
            return None
        sess = out.get("session")
        meta = sess.get("metadata") if isinstance(sess, dict) and isinstance(sess.get("metadata"), dict) else {}
        gen = meta.get("git_metadata_generation")
        return int(gen) if isinstance(gen, int) else 1

    def publish_git_metadata(
        self,
        session_id: SessionId,
        cwd: str,
        generation: int,
        git_branch: Optional[str] = None,
        git_repo_root: Optional[str] = None,
    ) -> bool:
        self._ctx.require_writable()
        if self._creation_context.coordination_owner is not None:
            from .coordination_cp.session_observations import git
            if not session_id or not cwd or type(generation) is not int or generation < 1:
                return False
            if not ((git_branch or '').strip() or (git_repo_root or '').strip()):return False
            if generation>2**63-1:raise AuthorityRefusal('storage_unavailable')
            return git(self._creation_context, session_id, cwd, generation, git_branch, git_repo_root)
        if not session_id or not cwd or generation < 1:
            return False
        if not ((git_branch or "").strip() or (git_repo_root or "").strip()):
            return False
        body: dict[str, Any] = {"operation": "git_metadata", "cwd": cwd, "generation": generation}
        if git_branch:
            body["git_branch"] = git_branch
        if git_repo_root:
            body["git_repo_root"] = git_repo_root
        out = lifecycle(self._ctx, session_id, body)
        return bool((out or {}).get("updated"))

    def set_archived(self, session_id: SessionId, archived: bool, *, notify: bool = True) -> ArchiveChange:
        if self._ctx.coordination_owner is not None:
            from .coordination_cp.session_flags import change
            return change(self._ctx, session_id, 'archive', archived, notify=notify)
        self._ctx.require_writable()
        found = self._fetch(session_id)
        if found is None:
            return ArchiveChange(changed=False)
        record = session_record(found[0])
        if archived and record.title == CANONICAL_BOT_CHAT_TITLE:
            raise CapabilityUnsupported("aurora:sessions.set_archived(canonical_bot_chat)")
        for member in found[1]:
            self._patch(member, {"archived": archived, "metadata": {"auto_archived": False}})
        flipped = archived and not record.archived
        return ArchiveChange(changed=True, archived_ids=found[1] if flipped and notify else ())

    def set_pinned(self, session_id: SessionId, pinned: bool) -> bool:
        if self._ctx.coordination_owner is not None:
            from .coordination_cp.session_flags import change
            return change(self._ctx, session_id, 'pin', pinned)
        self._ctx.require_writable()
        found = self._fetch(session_id)
        if found is None:
            return False
        record = session_record(found[0])
        body: dict[str, Any] = {"pinned": pinned}
        if pinned and not (record.hidden and record.title == CANONICAL_BOT_CHAT_TITLE):
            body["hidden"] = False
        for member in found[1]:
            self._patch(member, body)
        return True

    def set_hidden(self, session_id: SessionId, hidden: bool) -> bool:
        if self._ctx.coordination_owner is not None:
            from .coordination_cp.session_flags import change
            return change(self._ctx, session_id, 'hide', hidden)
        return self._patch_lineage(session_id, {"hidden": hidden}) is not None

    def set_read(self, session_id: SessionId, read: bool = True) -> bool:
        if self._ctx.coordination_owner is not None:
            from .coordination_cp.session_flags import change
            return change(self._ctx, session_id, 'read', read)
        self._ctx.require_writable()
        if read:
            return self._patch_lineage(session_id, {"mark_read": True}) is not None
        found = self._fetch(session_id)
        if found is None:
            return False
        for member in found[1]:
            self._ctx.transport.request(
                "PUT",
                f"/v1/sessions/{quote(member)}",
                body={"last_read_at": 0},
                entity_id=str(member),
            )
        return True

    def unarchive_recoverable(self, session_id: SessionId) -> bool:
        if self._ctx.coordination_owner is not None:
            from .coordination_cp.session_flags import change
            return change(self._ctx, session_id, 'recover', False)
        from ._lineage import AuroraLineage

        self._ctx.require_writable()
        found = self._fetch(session_id)
        if found is None:
            return False
        rec = session_record(found[0])
        if not rec.archived:
            return False
        tip_id = AuroraLineage(self._ctx).tip(session_id)
        tip = self.get(tip_id) or rec
        if tip.end_reason not in RECOVERABLE_END_REASONS:
            return False
        for member in found[1]:
            self._patch(member, {"archived": False, "metadata": {"auto_archived": False}})
        self._ctx.transport.request(
            "PUT",
            f"/v1/sessions/{quote(tip_id)}",
            body={"clear_ended_at": True, "metadata": {"end_reason": None}},
            entity_id=str(tip_id),
        )
        return True

    def delete_many(
        self,
        session_ids: Sequence[SessionId],
        *,
        skip_guarded: bool = False,
        include_compression_chain: bool = False,
        media_root: str,
    ) -> DeleteManyOutcome:
        from ._admissions import AuroraAdmissions

        ctx: Context = self._ctx
        ctx.require_writable()
        admissions = AuroraAdmissions(ctx)
        deleted = 0
        skipped_guarded: list[SessionId] = []
        removed: list[SessionId] = []
        already_removed: set[SessionId] = set()
        for sid in dict.fromkeys(SessionId(str(s)) for s in session_ids if s):
            if sid in already_removed:
                continue
            found = self._fetch(sid)
            if found is None:
                continue
            targets = found[1] if include_compression_chain else (sid,)
            if skip_guarded and any(admissions.ledger_busy(str(t), str(t)) for t in targets):
                skipped_guarded.append(sid)
                continue
            for target in targets:
                if target in already_removed:
                    continue
                ctx.transport.request(
                    "DELETE",
                    f"/v1/sessions/{quote(target)}",
                    entity_id=str(target),
                )
                already_removed.add(target)
                removed.append(target)
            deleted += 1
        return DeleteManyOutcome(
            deleted=deleted,
            skipped_guarded=tuple(sorted(skipped_guarded)),
            removed_ids=tuple(removed),
        )

    def delete_if_empty(self, session_id: SessionId, *, media_root: str) -> tuple[SessionId, ...]:
        from ._admissions import AuroraAdmissions

        self._ctx.require_writable()
        if not self.is_empty_candidate(session_id):
            return ()
        if AuroraAdmissions(self._ctx).ledger_busy(str(session_id), str(session_id)):
            return ()
        self._ctx.transport.request("DELETE", f"/v1/sessions/{quote(session_id)}", entity_id=str(session_id))
        _invalidate_session_profile(self._ctx, str(session_id))
        return (session_id,)

    def delete_empty(self, *, media_root: str) -> tuple[SessionId, ...]:
        self._ctx.require_writable()
        out = self._ctx.transport.request(
            "DELETE",
            "/v1/sessions/empty",
            query={"profile_name": self._ctx.profile},
        )
        deleted = tuple(SessionId(str(i)) for i in ((out or {}).get("deleted_ids") or ()))
        for sid in deleted:
            _invalidate_session_profile(self._ctx, str(sid))
        return deleted

    def backfill_repo_roots(self, cwd_to_root: Mapping[str, str]) -> None:
        self._ctx.require_writable()
        if not cwd_to_root:
            return
        rows = self._fetch_all_raw({
            "profile_name": self._ctx.profile,
            "archived": "include",
            "include_hidden": "true",
            "include_children": "true",
            "include_subagents": "true",
        })
        for raw in rows:
            rec = session_record(raw)
            if rec.cwd and not rec.git_repo_root and rec.cwd in cwd_to_root:
                self._patch(rec.session_id, {"metadata": {"git_repo_root": cwd_to_root[rec.cwd]}})

    def backfill_session_owners(self, *, stamp: Optional[str] = None) -> int:
        # Control plane rows always carry a non-null profile_name column.
        self._ctx.require_writable()
        return 0

    def backfill_acp_session_cwds(self) -> int:
        self._ctx.require_writable()
        return 0

    def retag_worker_sessions(self, workspaces_root: str) -> int:
        self._ctx.require_writable()
        return 0

    def touch_activity(
        self,
        session_id: SessionId,
        at: Optional[float] = None,
        *,
        description: Optional[str] = None,
        provenance: Optional[str] = None,
    ) -> None:
        self._ctx.require_writable()
        if self._ctx.coordination_owner is not None:
            from .coordination_cp.session_observations import touch
            if not session_id:return
            return touch(self._ctx, session_id, float(at) if at is not None else time.time(), description, provenance)
        if self._fetch(session_id) is None:
            return
        stamp = float(at) if at is not None else time.time()
        meta: dict[str, Any] = {}
        if description is not None:
            meta["last_activity_description"] = bound_activity_description(description)
        if provenance is not None:
            meta["last_activity_provenance"] = normalize_activity_provenance(provenance)
        body: dict[str, Any] = {"last_activity_at": stamp}
        if meta:
            body["metadata"] = meta
        self._ctx.transport.request("PUT", f"/v1/sessions/{quote(session_id)}", body=body, entity_id=str(session_id))

    def clear_activity_labels(self, session_id: SessionId) -> None:
        self._ctx.require_writable()
        if self._ctx.coordination_owner is not None:
            from .coordination_cp.session_observations import clear
            if not session_id:return
            return clear(self._ctx, session_id)
        rec = self.get(session_id)
        if rec is None:
            return
        if rec.last_activity_description is None and rec.last_activity_provenance is None:
            return
        self._patch(
            session_id,
            {"metadata": {"last_activity_description": None, "last_activity_provenance": None}},
        )
