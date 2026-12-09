"""Session row and listing projections shared by persistence backends."""

from __future__ import annotations

import json
import re
from persistence import SessionId
from persistence.conversation.model_config import _parse_model_config
from persistence.conversation.sessions import SessionLineageKind, SessionListEntry, SessionRecencyEntry, SessionRecord, TitleSource, is_corrupt_model_config
from persistence.core.conventions import UNTRUSTED_INSTANT, stored_instant
from typing import Any, Mapping, Optional, Sequence


_MARKERS = (
    ("_delegate_from", SessionLineageKind.DELEGATE),
    ("_branched_from", SessionLineageKind.BRANCH),
    ("_reset_from", SessionLineageKind.RESET),
)


_MARKER_OF_KIND = {kind: key for key, kind in _MARKERS}


_TITLE_SOURCES = {source.value: source for source in TitleSource}


_PROMPT_HASH = re.compile(r"[0-9a-f]{64}")


def _stripped(value: Any) -> Optional[str]:
    return value.strip() if isinstance(value, str) and value.strip() else None


def _json_value(text: Any) -> Any:
    """A stored JSON column decoded, ``None`` when unset or unreadable."""
    if not isinstance(text, str) or not text:
        return None
    try:
        return json.loads(text)
    except ValueError:
        return None


def _tool_pin(text: Any) -> Any:
    """The decoded ``tools[]`` pin; ``None`` for an unresolved content hash."""
    return None if isinstance(text, str) and _PROMPT_HASH.fullmatch(text) else _json_value(text)


def _ids(values: Sequence[str]) -> tuple[SessionId, ...]:
    return tuple(SessionId(value) for value in values)


def session_record(row: Mapping[str, Any]) -> SessionRecord:
    """The record of one legacy session dict (``get_session`` and the listing rows; a compact row lacks the prompt
    columns)."""
    config = _parse_model_config(row.get("model_config"))
    kind, origin_id = SessionLineageKind.NONE, None
    for key, marker_kind in _MARKERS:
        if _stripped(config.get(key)):
            kind, origin_id = marker_kind, config[key]
            break
    origin = _json_value(row.get("origin_json"))
    # A stored instant that is not a trusted epoch reads degraded: unset, or the untrusted floor for ``started_at``.
    started = stored_instant(row.get("started_at"), session_id=row["id"], field="started_at")
    ended = stored_instant(row.get("ended_at"), session_id=row["id"], field="ended_at")
    return SessionRecord(
        session_id=SessionId(row["id"]),
        source=row.get("source") or "",
        created_source=row.get("created_source"),
        user_id=row.get("user_id"),
        session_key=row.get("session_key"),
        chat_id=row.get("chat_id"),
        chat_type=row.get("chat_type"),
        thread_id=row.get("thread_id"),
        display_name=row.get("display_name"),
        origin=dict(origin) if isinstance(origin, Mapping) else None,
        expiry_finalized=bool(row.get("expiry_finalized")),
        model=row.get("model"),
        model_config=config,
        system_prompt=row.get("system_prompt"),
        system_prompt_hash=row.get("system_prompt_hash"),
        parent_session_id=row.get("parent_session_id"),
        lineage_kind=kind,
        reset_from=_stripped(config.get("_reset_from")),
        branched_from=_stripped(config.get("_branched_from")),
        started_at=(started or UNTRUSTED_INSTANT).timestamp(),
        ended_at=None if ended is None else ended.timestamp(),
        end_reason=row.get("end_reason"),
        message_count=row.get("message_count", 0),
        tool_call_count=row.get("tool_call_count", 0),
        input_tokens=row.get("input_tokens", 0),
        output_tokens=row.get("output_tokens", 0),
        cache_read_tokens=row.get("cache_read_tokens", 0),
        cache_write_tokens=row.get("cache_write_tokens", 0),
        reasoning_tokens=row.get("reasoning_tokens", 0),
        api_call_count=row.get("api_call_count", 0),
        estimated_cost_usd=row.get("estimated_cost_usd"),
        actual_cost_usd=row.get("actual_cost_usd"),
        billing_provider=row.get("billing_provider"),
        billing_base_url=row.get("billing_base_url"),
        billing_mode=row.get("billing_mode"),
        cost_status=row.get("cost_status"),
        cost_source=row.get("cost_source"),
        pricing_version=row.get("pricing_version"),
        cwd=row.get("cwd"),
        git_branch=row.get("git_branch"),
        git_repo_root=row.get("git_repo_root"),
        git_metadata_generation=int(row.get("git_metadata_generation") or 0),
        title=row.get("title"),
        title_source=_TITLE_SOURCES.get(row.get("title_source")),
        last_activity_at=row.get("last_activity_at"),
        last_activity_description=row.get("last_activity_description"),
        last_activity_provenance=row.get("last_activity_provenance"),
        handoff_state=row.get("handoff_state"),
        handoff_platform=row.get("handoff_platform"),
        handoff_error=row.get("handoff_error"),
        compression_failure_cooldown_until=row.get("compression_failure_cooldown_until"),
        compression_failure_error=row.get("compression_failure_error"),
        compression_fallback_streak=int(row.get("compression_fallback_streak") or 0),
        compression_ineffective_count=int(row.get("compression_ineffective_count") or 0),
        compression_recovery_deadline=row.get("compression_recovery_deadline"),
        compression_overload_streak=int(row.get("compression_overload_streak") or 0),
        profile_name=row.get("profile_name"),
        transport_profile=row.get("transport_profile"),
        rewind_count=int(row.get("rewind_count") or 0),
        archived=bool(row.get("archived")),
        auto_archived=bool(row.get("auto_archived")),
        pinned=bool(row.get("pinned")),
        hidden=bool(row.get("hidden")),
        last_read_at=row.get("last_read_at"),
        tool_pin=_tool_pin(row.get("tool_names")),
        transcript_revision=int(row.get("transcript_revision") or 0),
        runtime_revision=int(row.get("runtime_revision") or 0),
        runtime_generation=int(row.get("runtime_generation") or 0),
        lineage_origin_id=origin_id,
        model_config_corrupt=is_corrupt_model_config(row.get("model_config")),
        model_config_json=row.get("model_config"),
        origin_json=row.get("origin_json"),
        tool_names=row.get("tool_names"),
        prompt_cache_clock=row.get("prompt_cache_clock"),
    )


def _last_active(row: Mapping[str, Any]) -> Optional[float]:
    value = row.get("last_active")
    return None if value is None else float(value)


def _list_entry(holder: Any, row: Mapping[str, Any], *, compact: bool = False) -> SessionListEntry:
    """One listing entry of a rich row; a row the store did not mark ``unread`` takes the store's unread rule."""
    return SessionListEntry(
        session=session_record(row),
        preview=row.get("preview") or "",
        unread=bool(row["unread"]) if "unread" in row else session_unread(dict(row)),
        last_active=_last_active(row),
        lineage_root_id=row.get("_lineage_root_id"),
        lineage_ids=_ids(row.get("_lineage_ids") or ()),
        continuation_kind=row.get("continuation_kind"),
        compact=compact,
    )


def _recency_entry(row: Mapping[str, Any]) -> SessionRecencyEntry:
    return SessionRecencyEntry(session=session_record(row), last_active=_last_active(row))


def session_unread(session_row: dict[str, Any]) -> bool:
    """Unread = activity postdates the ``last_read_at`` watermark (NULL = read)."""
    last_read = session_row.get("last_read_at")
    if last_read is None:
        return False
    last_active = session_row.get("last_active") or session_row.get("started_at")
    return float(last_active or 0) > float(last_read)
