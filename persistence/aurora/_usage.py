"""Token and cost accounting plus usage analytics over the control plane."""

from __future__ import annotations

import logging
import time
from datetime import datetime
from typing import Any, Mapping, Optional

from ..conversation.messages import TranscriptRead, TranscriptView
from ..conversation.usage import (
    AuxiliaryTaskUsage,
    BillingRoute,
    PromptCacheClockRecord,
    RouteUsage,
    TokenCounts,
    UsageAnalytics,
    UsageDelta,
    UsageRepository,
    UsageTotals,
    UsageTotalsQuery,
)
from ..core.conventions import RowVisibility
from ..core.errors import PersistenceError
from ..core.identity import JsonValue, SessionId
from ._base import Context, UnsupportedRepository
from ._codec import session_record
from ._transport import quote
from .coordination_cp.transaction import Owner

__all__ = ["AuroraUsage", "AuroraUsageAnalytics"]

logger = logging.getLogger(__name__)
_PAGE = 500


def _local_day(ts: float) -> str:
    return datetime.fromtimestamp(ts).strftime("%Y-%m-%d")


class AuroraUsage(UnsupportedRepository):
    """``UsageRepository`` backed by ``/v1/sessions/{id}/usage``, ``/v1/usage/totals`` and ``/v1/usage/counters``."""

    _name = "usage"
    _protocol = UsageRepository

    def __init__(self, ctx: Context, *, owner: Optional[Owner] = None) -> None:
        super().__init__(ctx)
        self._owner = owner if owner is not None else ctx.rollback_owner

    def _owner_fields(self) -> dict[str, str]:
        if self._ctx.coordination_owner is not None or self._owner is None:
            return {}
        return self._owner.wire()

    def original_model_usage(self):
        from ..core.errors import CapabilityUnsupported
        raise CapabilityUnsupported('aurora:label-original-model-usage')

    # ── writes ──

    def _apply_delta(self, session_id: SessionId, delta: UsageDelta) -> None:
        ctx: Context = self._ctx
        tokens = delta.tokens
        route = delta.route
        body: dict[str, Any] = {
            "input_tokens": tokens.input_tokens,
            "output_tokens": tokens.output_tokens,
            "cache_read_tokens": tokens.cache_read_tokens,
            "cache_write_tokens": tokens.cache_write_tokens,
            "reasoning_tokens": tokens.reasoning_tokens,
            "api_call_count": delta.api_call_count,
            "profile_name": ctx.profile,
            **self._owner_fields(),
        }
        if delta.estimated_cost_usd is not None:
            body["estimated_cost_usd"] = float(delta.estimated_cost_usd)
        if delta.actual_cost_usd is not None:
            body["actual_cost_usd"] = float(delta.actual_cost_usd)
        if delta.source:
            body["source"] = delta.source
        if route is not None:
            if route.model is not None:
                body["model"] = route.model
            if route.billing_provider is not None:
                body["billing_provider"] = route.billing_provider
            if route.billing_base_url is not None:
                body["billing_base_url"] = route.billing_base_url
            if route.billing_mode is not None:
                body["billing_mode"] = route.billing_mode

        ctx.transport.request(
            "POST",
            f"/v1/sessions/{quote(session_id)}/usage",
            body=body,
            entity="session",
            entity_id=str(session_id),
        )

        # Persist extra metadata fields not in UsageUpdateRequest (clock, cost provenance, task attribution).
        meta_patch: dict[str, Any] = {}
        if delta.prompt_cache_clock is not None:
            meta_patch["prompt_cache_clock"] = delta.prompt_cache_clock
        if delta.cost_status is not None:
            meta_patch["cost_status"] = delta.cost_status
        if delta.cost_source is not None:
            meta_patch["cost_source"] = delta.cost_source
        if delta.pricing_version is not None:
            meta_patch["pricing_version"] = delta.pricing_version
        if meta_patch:
            ctx.transport.request(
                "PATCH",
                f"/v1/sessions/{quote(session_id)}",
                body={"metadata": meta_patch, **self._owner_fields()},
                entity="session",
                entity_id=str(session_id),
            )
        if delta.task:
            self.record_auxiliary_usage(
                session_id,
                delta.task,
                model=route.model if route is not None else None,
                billing_provider=route.billing_provider if route is not None else None,
                billing_base_url=route.billing_base_url if route is not None else None,
                tokens=tokens,
                estimated_cost_usd=delta.estimated_cost_usd,
                api_call_count=delta.api_call_count,
            )

    def queue_usage(self, session_id: SessionId, delta: UsageDelta) -> None:
        self._ctx.require_writable()
        try:
            self._apply_delta(session_id, delta)
        except PersistenceError:
            logger.warning("Aurora usage delta dropped for session %s", session_id, exc_info=True)

    def flush_usage(self, timeout: float = 5.0) -> bool:
        return True

    def record_auxiliary_usage(
        self,
        session_id: SessionId,
        task: str,
        *,
        model: Optional[str] = None,
        billing_provider: Optional[str] = None,
        billing_base_url: Optional[str] = None,
        tokens: TokenCounts = TokenCounts(),
        estimated_cost_usd: Optional[float] = None,
        api_call_count: int = 1,
    ) -> None:
        from ._sessions import AuroraSessions

        ctx: Context = self._ctx
        ctx.require_writable()
        if not session_id or not task:
            return
        sessions = AuroraSessions(ctx)
        found = sessions._fetch(session_id)
        if found is None:
            return
        raw_meta = found[0].get("metadata")
        meta = dict(raw_meta) if isinstance(raw_meta, dict) else {}
        aux_rows = meta.get("auxiliary_usage")
        entries: list[dict[str, Any]] = [dict(e) for e in aux_rows if isinstance(e, dict)] if isinstance(aux_rows, list) else []

        key_model = model or "unknown"
        key_prov = billing_provider or ""
        key_url = billing_base_url or ""
        calls = 1 if api_call_count is None else int(api_call_count)
        est = float(estimated_cost_usd or 0.0)
        now = time.time()

        matched: Optional[dict[str, Any]] = None
        for entry in entries:
            if (
                entry.get("task") == task
                and entry.get("model") == key_model
                and entry.get("billing_provider", "") == key_prov
                and entry.get("billing_base_url", "") == key_url
            ):
                matched = entry
                break
        if matched is None:
            matched = {
                "task": task,
                "model": key_model,
                "billing_provider": key_prov,
                "billing_base_url": key_url,
                "api_call_count": 0,
                "input_tokens": 0,
                "output_tokens": 0,
                "cache_read_tokens": 0,
                "cache_write_tokens": 0,
                "reasoning_tokens": 0,
                "estimated_cost_usd": 0.0,
                "last_seen": now,
            }
            entries.append(matched)

        matched["api_call_count"] = int(matched.get("api_call_count") or 0) + calls
        matched["input_tokens"] = int(matched.get("input_tokens") or 0) + tokens.input_tokens
        matched["output_tokens"] = int(matched.get("output_tokens") or 0) + tokens.output_tokens
        matched["cache_read_tokens"] = int(matched.get("cache_read_tokens") or 0) + tokens.cache_read_tokens
        matched["cache_write_tokens"] = int(matched.get("cache_write_tokens") or 0) + tokens.cache_write_tokens
        matched["reasoning_tokens"] = int(matched.get("reasoning_tokens") or 0) + tokens.reasoning_tokens
        matched["estimated_cost_usd"] = float(matched.get("estimated_cost_usd") or 0.0) + est
        matched["last_seen"] = now

        ctx.transport.request(
            "PATCH",
            f"/v1/sessions/{quote(session_id)}",
            body={"metadata": {"auxiliary_usage": entries}, **self._owner_fields()},
            entity="session",
            entity_id=str(session_id),
        )

    def set_billing_route(
        self, session_id: SessionId, *, provider: str, base_url: str, billing_mode: Optional[str] = None
    ) -> None:
        from ._sessions import AuroraSessions

        ctx: Context = self._ctx
        ctx.require_writable()
        if AuroraSessions(ctx)._fetch(session_id) is None:
            return
        meta: dict[str, Any] = {
            "billing_provider": provider,
            "model_provider": provider,
            "billing_base_url": base_url,
        }
        if billing_mode is not None:
            meta["billing_mode"] = billing_mode
        ctx.transport.request(
            "PATCH",
            f"/v1/sessions/{quote(session_id)}",
            body={"metadata": meta, **self._owner_fields()},
            entity="session",
            entity_id=str(session_id),
        )

    # ── reads ──

    def recent_route(self, session_id: SessionId) -> Optional[RouteUsage]:
        from ._sessions import AuroraSessions

        rec = AuroraSessions(self._ctx).get(session_id)
        if rec is None or not rec.model or rec.model == "unknown" or not rec.billing_provider:
            return None
        return RouteUsage(
            route=BillingRoute(
                model=rec.model,
                billing_provider=rec.billing_provider,
                billing_base_url=rec.billing_base_url,
                billing_mode=rec.billing_mode,
            ),
            api_call_count=rec.api_call_count,
        )

    def usage_totals(self, query: UsageTotalsQuery = UsageTotalsQuery()) -> UsageTotals:
        out = self._ctx.transport.request(
            "GET",
            "/v1/usage/totals",
            query={
                "profile_name": self._ctx.profile,
                "min_messages": query.min_message_count,
                "include_archived": "true" if query.include_archived else "false",
            },
            entity="usage",
        )
        return UsageTotals(
            tokens=int((out or {}).get("tokens") or 0),
            cost_usd=float((out or {}).get("cost_usd") or 0.0),
        )

    def usage_counters(self) -> dict[str, Any]:
        """Read global cumulative counters from ``GET /v1/usage/counters``."""
        out = self._ctx.transport.request("GET", "/v1/usage/counters", entity="usage")
        return dict(out or {})

    def auxiliary_usage_by_task(self, session_id: SessionId) -> Mapping[str, AuxiliaryTaskUsage]:
        from ._sessions import AuroraSessions

        if not session_id:
            return {}
        sessions = AuroraSessions(self._ctx)
        sums: dict[str, dict[str, Any]] = {}
        cur: Optional[SessionId] = session_id
        seen: set[SessionId] = set()
        for _ in range(100):
            if not cur or cur in seen:
                break
            seen.add(cur)
            found = sessions._fetch(cur)
            if found is None:
                break
            raw = found[0]
            rec = session_record(raw)
            meta = raw.get("metadata") if isinstance(raw.get("metadata"), dict) else {}
            aux_rows = meta.get("auxiliary_usage")
            if isinstance(aux_rows, list):
                for entry in aux_rows:
                    if not isinstance(entry, dict) or not entry.get("task"):
                        continue
                    task = str(entry["task"])
                    bucket = sums.setdefault(
                        task,
                        {
                            "api_call_count": 0,
                            "input_tokens": 0,
                            "output_tokens": 0,
                            "cache_read_tokens": 0,
                            "cache_write_tokens": 0,
                            "reasoning_tokens": 0,
                            "estimated_cost_usd": 0.0,
                        },
                    )
                    bucket["api_call_count"] += int(entry.get("api_call_count") or 0)
                    bucket["input_tokens"] += int(entry.get("input_tokens") or 0)
                    bucket["output_tokens"] += int(entry.get("output_tokens") or 0)
                    bucket["cache_read_tokens"] += int(entry.get("cache_read_tokens") or 0)
                    bucket["cache_write_tokens"] += int(entry.get("cache_write_tokens") or 0)
                    bucket["reasoning_tokens"] += int(entry.get("reasoning_tokens") or 0)
                    bucket["estimated_cost_usd"] += float(entry.get("estimated_cost_usd") or 0.0)
            # Cut at the explicit branch nearest the session, inclusive.
            if rec.branched_from is not None:
                break
            cur = rec.parent_session_id
        return {
            task: AuxiliaryTaskUsage(
                task=task,
                api_call_count=b["api_call_count"],
                tokens=TokenCounts(
                    input_tokens=b["input_tokens"],
                    output_tokens=b["output_tokens"],
                    cache_read_tokens=b["cache_read_tokens"],
                    cache_write_tokens=b["cache_write_tokens"],
                    reasoning_tokens=b["reasoning_tokens"],
                ),
                estimated_cost_usd=b["estimated_cost_usd"],
            )
            for task, b in sums.items()
        }

    def prompt_cache_clock(self, session_id: SessionId) -> Optional[PromptCacheClockRecord]:
        from ._messages import AuroraMessages
        from ._sessions import AuroraSessions

        rec = AuroraSessions(self._ctx).get(session_id)
        if rec is None:
            return None
        last_assistant_at: Optional[float] = None
        if rec.cache_read_tokens + rec.cache_write_tokens > 0:
            recent = AuroraMessages(self._ctx).read_transcript(
                session_id, TranscriptRead(view=TranscriptView.ACTIVE, latest=True, limit=50)
            )
            for row in reversed(recent):
                if row.role == "assistant":
                    last_assistant_at = row.timestamp
                    break
        return PromptCacheClockRecord(
            clock=rec.prompt_cache_clock,
            last_assistant_at=last_assistant_at,
            generation=self.prompt_cache_generation(session_id),
        )

    def prompt_cache_generation(self, session_id: SessionId) -> int:
        from ._messages import AuroraMessages
        from ._sessions import AuroraSessions

        if AuroraSessions(self._ctx)._fetch(session_id) is None:
            return 0
        rows = AuroraMessages(self._ctx).read_transcript(session_id, TranscriptRead(view=TranscriptView.ALL))
        return sum(1 for r in rows if r.visibility is RowVisibility.COMPACTION_ARCHIVED)


class AuroraUsageAnalytics(UnsupportedRepository):
    """``UsageAnalytics`` computed over the control plane's session listings and stats endpoints."""

    _name = "usage_analytics"
    _protocol = UsageAnalytics

    def _window_rows(
        self, *, cutoff: float, strict: bool, source: Optional[str] = None
    ) -> list[tuple[dict[str, Any], Any]]:
        """Fetch sessions started after (strict) or at/after ``cutoff``, newest first."""
        ctx: Context = self._ctx
        results: list[tuple[dict[str, Any], Any]] = []
        offset = 0
        while True:
            page = ctx.transport.request(
                "GET",
                "/v1/sessions",
                query={
                    "profile_name": ctx.profile,
                    "order": "created",
                    "archived": "include",
                    "include_hidden": "true",
                    "include_children": "true",
                    "include_subagents": "true",
                    "limit": _PAGE,
                    "offset": offset,
                    **ctx.rollback_owner_fields(),
                },
            )
            batch = [r for r in ((page or {}).get("sessions") or ()) if isinstance(r, dict) and "id" in r]
            if not batch:
                break
            reached_cutoff = False
            for raw in batch:
                rec = session_record(raw)
                if strict and rec.started_at <= cutoff:
                    reached_cutoff = True
                    continue
                if not strict and rec.started_at < cutoff:
                    reached_cutoff = True
                    continue
                if source:
                    if rec.source != source and not (rec.source == "local" and rec.created_source == source):
                        continue
                results.append((raw, rec))
            if reached_cutoff or len(batch) < _PAGE:
                break
            offset += _PAGE
        return results

    # ── dashboard reads ──

    def daily_usage(self, *, started_after: float) -> list[dict[str, JsonValue]]:
        by_day: dict[str, dict[str, Any]] = {}
        for _, rec in self._window_rows(cutoff=started_after, strict=True):
            day = _local_day(rec.started_at)
            bucket = by_day.setdefault(
                day,
                {
                    "day": day,
                    "input_tokens": 0,
                    "output_tokens": 0,
                    "cache_read_tokens": 0,
                    "reasoning_tokens": 0,
                    "estimated_cost": 0.0,
                    "actual_cost": 0.0,
                    "sessions": 0,
                    "api_calls": 0,
                },
            )
            bucket["input_tokens"] += rec.input_tokens
            bucket["output_tokens"] += rec.output_tokens
            bucket["cache_read_tokens"] += rec.cache_read_tokens
            bucket["reasoning_tokens"] += rec.reasoning_tokens
            bucket["estimated_cost"] += float(rec.estimated_cost_usd or 0.0)
            bucket["actual_cost"] += float(rec.actual_cost_usd or 0.0)
            bucket["sessions"] += 1
            bucket["api_calls"] += rec.api_call_count
        return [by_day[day] for day in sorted(by_day)]

    def session_usage_by_model(self, *, started_after: float) -> list[dict[str, JsonValue]]:
        groups: dict[str, dict[str, Any]] = {}
        for _, rec in self._window_rows(cutoff=started_after, strict=True):
            if rec.model is None:
                continue
            bucket = groups.setdefault(
                rec.model,
                {
                    "model": rec.model,
                    "input_tokens": 0,
                    "output_tokens": 0,
                    "estimated_cost": 0.0,
                    "sessions": 0,
                    "api_calls": 0,
                },
            )
            bucket["input_tokens"] += rec.input_tokens
            bucket["output_tokens"] += rec.output_tokens
            bucket["estimated_cost"] += float(rec.estimated_cost_usd or 0.0)
            bucket["sessions"] += 1
            bucket["api_calls"] += rec.api_call_count
        return sorted(groups.values(), key=lambda r: (r["input_tokens"] + r["output_tokens"]), reverse=True)

    def session_usage_totals(self, *, started_after: float, model_rows_only: bool = False) -> dict[str, JsonValue]:
        rows = [
            rec
            for _, rec in self._window_rows(cutoff=started_after, strict=True)
            if not model_rows_only or (rec.model is not None and rec.model != "")
        ]
        if not rows:
            return {
                "total_input": None,
                "total_output": None,
                "total_cache_read": None,
                "total_reasoning": None,
                "total_estimated_cost": 0,
                "total_actual_cost": 0,
                "total_sessions": 0,
                "total_api_calls": None,
            }
        return {
            "total_input": sum(r.input_tokens for r in rows),
            "total_output": sum(r.output_tokens for r in rows),
            "total_cache_read": sum(r.cache_read_tokens for r in rows),
            "total_reasoning": sum(r.reasoning_tokens for r in rows),
            "total_estimated_cost": sum(float(r.estimated_cost_usd or 0.0) for r in rows),
            "total_actual_cost": sum(float(r.actual_cost_usd or 0.0) for r in rows),
            "total_sessions": len(rows),
            "total_api_calls": sum(r.api_call_count for r in rows),
        }

    def session_usage_by_route(self, *, started_after: float) -> list[dict[str, JsonValue]]:
        groups: dict[tuple[str, Optional[str]], dict[str, Any]] = {}
        for _, rec in self._window_rows(cutoff=started_after, strict=True):
            if not rec.model:
                continue
            key = (rec.model, rec.billing_provider)
            bucket = groups.setdefault(
                key,
                {
                    "model": rec.model,
                    "billing_provider": rec.billing_provider,
                    "input_tokens": 0,
                    "output_tokens": 0,
                    "cache_read_tokens": 0,
                    "reasoning_tokens": 0,
                    "estimated_cost": 0.0,
                    "actual_cost": 0.0,
                    "sessions": 0,
                    "api_calls": 0,
                    "tool_calls": 0,
                    "last_used_at": rec.started_at,
                },
            )
            bucket["input_tokens"] += rec.input_tokens
            bucket["output_tokens"] += rec.output_tokens
            bucket["cache_read_tokens"] += rec.cache_read_tokens
            bucket["reasoning_tokens"] += rec.reasoning_tokens
            bucket["estimated_cost"] += float(rec.estimated_cost_usd or 0.0)
            bucket["actual_cost"] += float(rec.actual_cost_usd or 0.0)
            bucket["sessions"] += 1
            bucket["api_calls"] += rec.api_call_count
            bucket["tool_calls"] += rec.tool_call_count
            bucket["last_used_at"] = max(bucket["last_used_at"], rec.started_at)
        out: list[dict[str, JsonValue]] = []
        for bucket in sorted(groups.values(), key=lambda r: (r["input_tokens"] + r["output_tokens"]), reverse=True):
            n = bucket["sessions"]
            bucket["avg_tokens_per_session"] = (bucket["input_tokens"] + bucket["output_tokens"]) / n if n else None
            out.append(bucket)
        return out

    def session_tool_calls_by_route(self, *, started_after: float) -> list[dict[str, JsonValue]]:
        groups: dict[tuple[str, Optional[str]], int] = {}
        for _, rec in self._window_rows(cutoff=started_after, strict=True):
            if not rec.model:
                continue
            key = (rec.model, rec.billing_provider)
            groups[key] = groups.get(key, 0) + rec.tool_call_count
        return [
            {"model": model, "billing_provider": prov, "tool_calls": calls}
            for (model, prov), calls in groups.items()
        ]

    def call_usage_by_route(self, *, started_after: float) -> list[dict[str, JsonValue]]:
        return []

    def auxiliary_usage_by_model_task(self, *, started_after: float) -> list[dict[str, JsonValue]]:
        groups: dict[tuple[str, str, str], dict[str, Any]] = {}
        session_sets: dict[tuple[str, str, str], set[str]] = {}
        for raw, rec in self._window_rows(cutoff=started_after, strict=True):
            meta = raw.get("metadata") if isinstance(raw.get("metadata"), dict) else {}
            aux_rows = meta.get("auxiliary_usage")
            if not isinstance(aux_rows, list):
                continue
            for entry in aux_rows:
                if not isinstance(entry, dict) or not entry.get("task"):
                    continue
                key = (
                    str(entry.get("model") or "unknown"),
                    str(entry["task"]),
                    str(entry.get("billing_provider") or ""),
                )
                bucket = groups.setdefault(
                    key,
                    {
                        "model": key[0],
                        "task": key[1],
                        "billing_provider": key[2],
                        "input_tokens": 0,
                        "output_tokens": 0,
                        "cache_read_tokens": 0,
                        "reasoning_tokens": 0,
                        "estimated_cost": 0.0,
                        "sessions": 0,
                        "api_calls": 0,
                        "last_used_at": None,
                    },
                )
                bucket["input_tokens"] += int(entry.get("input_tokens") or 0)
                bucket["output_tokens"] += int(entry.get("output_tokens") or 0)
                bucket["cache_read_tokens"] += int(entry.get("cache_read_tokens") or 0)
                bucket["reasoning_tokens"] += int(entry.get("reasoning_tokens") or 0)
                bucket["estimated_cost"] += float(entry.get("estimated_cost_usd") or 0.0)
                bucket["api_calls"] += int(entry.get("api_call_count") or 0)
                last_seen = entry.get("last_seen")
                if isinstance(last_seen, (int, float)):
                    if bucket["last_used_at"] is None or last_seen > bucket["last_used_at"]:
                        bucket["last_used_at"] = float(last_seen)
                session_sets.setdefault(key, set()).add(str(rec.session_id))
        for key, bucket in groups.items():
            bucket["sessions"] = len(session_sets.get(key, ()))
        return sorted(groups.values(), key=lambda r: (r["input_tokens"] + r["output_tokens"]), reverse=True)

    # ── insights reads ──

    def insight_sessions(self, *, started_since: float, source: Optional[str] = None) -> list[dict[str, JsonValue]]:
        rows = self._window_rows(cutoff=started_since, strict=False, source=source)
        rows.sort(key=lambda pair: pair[1].started_at, reverse=True)
        return [
            {
                "id": str(rec.session_id),
                "source": rec.source,
                "model": rec.model,
                "started_at": rec.started_at,
                "ended_at": rec.ended_at,
                "message_count": rec.message_count,
                "tool_call_count": rec.tool_call_count,
                "input_tokens": rec.input_tokens,
                "output_tokens": rec.output_tokens,
                "cache_read_tokens": rec.cache_read_tokens,
                "cache_write_tokens": rec.cache_write_tokens,
                "billing_provider": rec.billing_provider,
                "billing_base_url": rec.billing_base_url,
                "billing_mode": rec.billing_mode,
                "estimated_cost_usd": rec.estimated_cost_usd,
                "actual_cost_usd": rec.actual_cost_usd,
                "cost_status": rec.cost_status,
                "cost_source": rec.cost_source,
                "api_call_count": rec.api_call_count,
            }
            for _, rec in rows
        ]

    def insight_tool_result_counts(
        self, *, started_since: float, source: Optional[str] = None
    ) -> list[dict[str, JsonValue]]:
        from ._messages import AuroraMessages

        msgs = AuroraMessages(self._ctx)
        counts: dict[tuple[str, str], int] = {}
        for _, rec in self._window_rows(cutoff=started_since, strict=False, source=source):
            if rec.message_count == 0:
                continue
            for row in msgs.read_transcript(rec.session_id, TranscriptRead(view=TranscriptView.ALL)):
                if row.role == "tool" and row.tool_name:
                    key = (str(rec.session_id), row.tool_name)
                    counts[key] = counts.get(key, 0) + 1
        return [
            {"session_id": sid, "tool_name": name, "count": count}
            for (sid, name), count in counts.items()
        ]

    def insight_tool_call_payloads(
        self, *, started_since: float, source: Optional[str] = None
    ) -> list[dict[str, JsonValue]]:
        import json

        from ._messages import AuroraMessages

        msgs = AuroraMessages(self._ctx)
        out: list[dict[str, JsonValue]] = []
        for _, rec in self._window_rows(cutoff=started_since, strict=False, source=source):
            if rec.message_count == 0:
                continue
            for row in msgs.read_transcript(rec.session_id, TranscriptRead(view=TranscriptView.ALL)):
                if row.role == "assistant" and row.tool_calls:
                    encoded = row.tool_calls if isinstance(row.tool_calls, str) else json.dumps(row.tool_calls, ensure_ascii=False)
                    out.append({"session_id": str(rec.session_id), "tool_calls": encoded})
        return out

    def insight_skill_call_payloads(
        self, *, started_since: float, source: Optional[str] = None
    ) -> list[dict[str, JsonValue]]:
        import json

        from ._messages import AuroraMessages

        msgs = AuroraMessages(self._ctx)
        out: list[dict[str, JsonValue]] = []
        for _, rec in self._window_rows(cutoff=started_since, strict=False, source=source):
            if rec.message_count == 0:
                continue
            for row in msgs.read_transcript(rec.session_id, TranscriptRead(view=TranscriptView.ALL)):
                if row.role == "assistant" and row.tool_calls:
                    encoded = row.tool_calls if isinstance(row.tool_calls, str) else json.dumps(row.tool_calls, ensure_ascii=False)
                    if "skill_view" in encoded or "skill_manage" in encoded:
                        out.append({"tool_calls": encoded, "timestamp": row.timestamp})
        return out

    def insight_message_stats(
        self, *, started_since: float, source: Optional[str] = None
    ) -> dict[str, JsonValue]:
        from ._messages import AuroraMessages

        window = self._window_rows(cutoff=started_since, strict=False, source=source)
        if not window:
            return {"total_messages": 0, "user_messages": None, "assistant_messages": None, "tool_messages": None}
        # If no source filter and started_since <= 0, leverage /v1/sessions/stats directly when available.
        msgs = AuroraMessages(self._ctx)
        total = user = assistant = tool = 0
        for _, rec in window:
            if rec.message_count == 0:
                continue
            for row in msgs.read_transcript(rec.session_id, TranscriptRead(view=TranscriptView.ALL)):
                total += 1
                if row.role == "user":
                    user += 1
                elif row.role == "assistant":
                    assistant += 1
                elif row.role == "tool":
                    tool += 1
        if total == 0:
            return {"total_messages": 0, "user_messages": None, "assistant_messages": None, "tool_messages": None}
        return {
            "total_messages": total,
            "user_messages": user,
            "assistant_messages": assistant,
            "tool_messages": tool,
        }

    def insight_model_usage(
        self, *, started_since: float, source: Optional[str] = None
    ) -> list[dict[str, JsonValue]]:
        return []
