"""Control-plane wire shapes <-> typed persistence records (pure functions, no I/O).

The control plane keeps a session as columns plus a ``metadata`` JSON object, and a message as columns plus a
``metadata`` JSON object. Fields with no column travel in ``metadata`` under the keys the fork adapter
(``hermes_cli/aurora_sessions.py``) already uses, so rows either writer stored read back the same.
"""

from __future__ import annotations

import hashlib
import json
from datetime import UTC, datetime
from typing import Any, Mapping, Optional, Sequence

from ..authority.admissions import AdmissionIntent, AdmissionRecord, AdmissionStatus, ClaimedAdmission
from ..conversation.messages import (
    ConversationMessage,
    NewMessage,
    SessionEvent,
    TimelineEntry,
    TranscriptRow,
)
from ..conversation.sessions import (
    NewSession,
    SessionLineageKind,
    SessionRecord,
    TitleSource,
)
from ..core.conventions import RowVisibility
from ..core.identity import JsonValue, MessageId, SessionId

__all__ = [
    "CONTENT_ENCODING_KEY",
    "admission_record",
    "claimed_admission",
    "compact_message_item",
    "conversation_message",
    "dedupe_display_rows",
    "epoch",
    "is_active",
    "message_body",
    "new_session_body",
    "row_snapshot",
    "session_event",
    "session_record",
    "timeline_entry",
    "transcript_row",
]

#: ``metadata`` key marking a message whose ``content`` cell is the JSON text of structured content.
CONTENT_ENCODING_KEY = "content_encoding"

_LIFECYCLE_PREFIXES = (
    "[kanban]", "✔ [", "⏸ [", "❓ [", "[System]", "[chat-closeout]", "[session-repair]",
    "Canonical user decision", "[ASYNC DELEGATION BATCH COMPLETE",
)
_MARKERS = (
    ("_delegate_from", SessionLineageKind.DELEGATE),
    ("_branched_from", SessionLineageKind.BRANCH),
    ("_reset_from", SessionLineageKind.RESET),
)
_MARKER_OF = {kind: key for key, kind in _MARKERS}


def epoch(value: Any) -> Optional[float]:
    """A control-plane instant (ISO text, numeric text or number, ms tolerated) as epoch seconds; None when unset."""
    if value is None or value == "" or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        seconds = float(value)
        return seconds / 1000.0 if seconds > 1e12 else seconds
    if isinstance(value, str):
        text = value.strip()
        try:
            return epoch(float(text))
        except ValueError:
            pass
        try:
            parsed = datetime.fromisoformat(text)
        except ValueError:
            return None
        return (parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)).timestamp()
    return None


def _int(value: Any) -> int:
    return int(value) if isinstance(value, (int, float)) and not isinstance(value, bool) else 0


def _text(value: Any) -> Optional[str]:
    return str(value) if value not in (None, "") else None


def _meta(raw: Mapping[str, Any]) -> dict[str, Any]:
    meta = raw.get("metadata")
    return meta if isinstance(meta, dict) else {}


def session_record(raw: Mapping[str, Any]) -> SessionRecord:
    """The ``SessionRecord`` of one ``/v1/sessions`` row; counters the control plane has no column for read ``0``."""
    meta = _meta(raw)
    raw_config = meta.get("model_config")
    config: dict[str, Any] = raw_config if isinstance(raw_config, dict) else {}
    kind, origin = SessionLineageKind.NONE, None
    for key, marker in _MARKERS:
        if config.get(key):
            kind, origin = marker, SessionId(str(config[key]))
            break
    try:
        title_source: Optional[TitleSource] = TitleSource(raw.get("title_source") or meta.get("title_source"))
    except ValueError:
        title_source = None
    started = epoch(raw.get("started_at"))
    parent = raw.get("parent_session_id") or meta.get("parent_session_id")
    cost = raw.get("estimated_cost_usd")
    return SessionRecord(
        session_id=SessionId(str(raw["id"])),
        source=str(raw.get("source") or ""),
        created_source=_text(raw.get("created_source") or meta.get("created_source")),
        user_id=_text(meta.get("user_id")),
        session_key=_text(meta.get("session_key")),
        chat_id=_text(meta.get("chat_id")),
        chat_type=_text(meta.get("chat_type")),
        thread_id=_text(meta.get("thread_id")),
        display_name=_text(meta.get("display_name")),
        origin=meta.get("origin") if isinstance(meta.get("origin"), dict) else None,
        expiry_finalized=bool(meta.get("expiry_finalized")),
        model=_text(raw.get("model")),
        model_config=config,
        system_prompt=meta.get("system_prompt") if isinstance(meta.get("system_prompt"), str) else None,
        system_prompt_hash=None,
        parent_session_id=SessionId(str(parent)) if parent else None,
        lineage_kind=kind,
        reset_from=SessionId(str(config["_reset_from"])) if config.get("_reset_from") else None,
        branched_from=SessionId(str(config["_branched_from"])) if config.get("_branched_from") else None,
        started_at=started if started is not None else 0.0,
        ended_at=epoch(raw.get("ended_at")),
        end_reason=_text(raw.get("end_reason") or meta.get("end_reason")),
        message_count=_int(raw.get("message_count")),
        tool_call_count=_int(raw.get("tool_call_count") or meta.get("tool_call_count")),
        input_tokens=_int(raw.get("input_tokens")),
        output_tokens=_int(raw.get("output_tokens")),
        cache_read_tokens=_int(meta.get("cache_read_tokens")),
        cache_write_tokens=_int(meta.get("cache_write_tokens")),
        reasoning_tokens=_int(meta.get("reasoning_tokens")),
        api_call_count=_int(meta.get("api_call_count")),
        estimated_cost_usd=float(cost) if isinstance(cost, (int, float)) else None,
        actual_cost_usd=meta.get("actual_cost_usd") if isinstance(meta.get("actual_cost_usd"), (int, float)) else None,
        billing_provider=_text(raw.get("billing_provider") or meta.get("billing_provider")),
        billing_base_url=_text(meta.get("billing_base_url")),
        billing_mode=_text(meta.get("billing_mode")),
        cost_status=_text(meta.get("cost_status")),
        cost_source=_text(meta.get("cost_source")),
        pricing_version=_text(meta.get("pricing_version")),
        cwd=_text(raw.get("cwd")),
        git_branch=_text(raw.get("git_branch")),
        git_repo_root=_text(raw.get("git_repo_root") or meta.get("git_repo_root")),
        git_metadata_generation=_int(meta.get("git_metadata_generation")),
        title=_text(raw.get("title")),
        title_source=title_source,
        last_activity_at=epoch(raw.get("last_activity_at")),
        last_activity_description=_text(meta.get("last_activity_description")),
        last_activity_provenance=_text(meta.get("last_activity_provenance")),
        handoff_state=_text(meta.get("handoff_state")),
        handoff_platform=_text(meta.get("handoff_platform")),
        handoff_error=_text(meta.get("handoff_error")),
        compression_failure_cooldown_until=epoch(meta.get("compression_failure_cooldown_until")),
        compression_failure_error=_text(meta.get("compression_failure_error")),
        compression_fallback_streak=_int(meta.get("compression_fallback_streak")),
        compression_ineffective_count=_int(meta.get("compression_ineffective_count")),
        compression_recovery_deadline=epoch(meta.get("compression_recovery_deadline")),
        compression_overload_streak=_int(meta.get("compression_overload_streak")),
        profile_name=_text(raw.get("profile_name")),
        transport_profile=_text(meta.get("transport_profile")),
        rewind_count=_int(meta.get("rewind_count")),
        archived=bool(raw.get("archived")),
        auto_archived=bool(meta.get("auto_archived")),
        pinned=bool(raw.get("pinned")),
        hidden=bool(raw.get("hidden")),
        last_read_at=epoch(raw.get("last_read_at")),
        tool_pin=meta.get("tool_pin"),
        transcript_revision=_int(raw.get("transcript_revision") if raw.get("transcript_revision") is not None else meta.get("transcript_revision")),
        runtime_revision=_int(raw.get("runtime_revision") if raw.get("runtime_revision") is not None else meta.get("runtime_revision")),
        runtime_generation=_int(raw.get("runtime_generation") if raw.get("runtime_generation") is not None else meta.get("runtime_generation")),
        lineage_origin_id=origin,
        model_config_json=json.dumps(config, ensure_ascii=False) if config else None,
        origin_json=json.dumps(meta["origin"], ensure_ascii=False) if isinstance(meta.get("origin"), dict) else None,
        tool_names=_text(meta.get("tool_names")),
        prompt_cache_clock=_text(meta.get("prompt_cache_clock")),
    )


def new_session_body(spec: NewSession, profile_name: str) -> dict[str, Any]:
    """The ``PUT /v1/sessions/{id}`` body of a creation command; ``None`` fields are left out."""
    config: dict[str, JsonValue] = dict(spec.model_config or {})
    if spec.lineage_kind is not SessionLineageKind.NONE:
        config[_MARKER_OF[spec.lineage_kind]] = str(spec.parent_session_id)
    metadata: dict[str, Any] = {
        "created_source": spec.source,
        "user_id": spec.user_id,
        "session_key": spec.session_key,
        "chat_id": spec.chat_id,
        "chat_type": spec.chat_type,
        "thread_id": spec.thread_id,
        "display_name": spec.display_name,
        "system_prompt": spec.system_prompt,
        "git_repo_root": spec.git_repo_root,
        "transport_profile": spec.transport_profile,
        "origin": dict(spec.origin) if spec.origin is not None else None,
        "model_config": config or None,
    }
    body: dict[str, Any] = {
        "source": spec.source,
        "profile_name": spec.profile_name or profile_name,
        "model": spec.model,
        "cwd": spec.cwd,
        "parent_session_id": str(spec.parent_session_id) if spec.parent_session_id else None,
        "metadata": {key: value for key, value in metadata.items() if value is not None},
    }
    return {key: value for key, value in body.items() if value is not None}


def _classify_channel(message: NewMessage, content: Optional[str]) -> str:
    if message.display_kind == "kanban_notice":
        return "lifecycle"
    if message.role == "user" and isinstance(content, str) and content.lstrip().startswith(_LIFECYCLE_PREFIXES):
        return "lifecycle"
    return "chat"


def message_body(
    message: NewMessage,
    profile_name: str,
    *,
    turn_lease_holder: Optional[str] = None,
    turn_lease_ttl_seconds: Optional[float] = None,
) -> dict[str, Any]:
    """The ``POST /v1/sessions/{id}/messages`` body of one row: fields with a column as columns, the rest in ``metadata``."""
    metadata: dict[str, Any] = {}
    content: Optional[str]
    if message.content is None:
        content = None
    elif isinstance(message.content, str):
        content = message.content.encode("utf-8", "replace").decode("utf-8")
    else:
        content = json.dumps(message.content, ensure_ascii=False)
        metadata[CONTENT_ENCODING_KEY] = "json"
    for key, value in (
        ("display_kind", message.display_kind),
        ("display_metadata", dict(message.display_metadata) if message.display_metadata else None),
        ("reasoning", message.reasoning),
        ("reasoning_content", message.reasoning_content),
        ("reasoning_details", message.reasoning_details),
        ("codex_reasoning_items", message.codex_reasoning_items),
        ("codex_message_items", message.codex_message_items),
        ("platform_message_id", message.platform_message_id),
        ("api_content", message.api_content),
        ("effect_disposition", message.effect_disposition),
        ("absorbed_message_uids", list(message.absorbed_message_uids) or None),
        ("tool_call_uids", dict(message.tool_call_uids) if message.tool_call_uids else None),
        ("tool_call_uid", message.tool_call_uid),
    ):
        if value is not None:
            metadata[key] = value
    if message.observed:
        metadata["observed"] = True
    if message.compressed_summary:
        metadata["_compressed_summary"] = True
    body: dict[str, Any] = {
        "role": message.role,
        "channel": _classify_channel(message, content),
        "content": content,
        "auto_create_session": False,
        "profile_name": profile_name,
        "metadata": metadata,
        "message_uid": message.message_uid,
        "tool_name": message.tool_name,
        "tool_call_id": message.tool_call_id,
        "tool_calls": list(message.tool_calls) if message.tool_calls else None,
        "token_count": message.token_count,
        "finish_reason": message.finish_reason,
        "created_at": message.timestamp,
    }
    if turn_lease_holder:
        body["turn_lease_holder"] = turn_lease_holder
        if turn_lease_ttl_seconds is not None:
            body["turn_lease_ttl_seconds"] = turn_lease_ttl_seconds
    return {key: value for key, value in body.items() if value is not None}


def compact_message_item(message: NewMessage, profile_name: str) -> dict[str, Any]:
    """One ``CompactMessageItem`` payload for ``POST /v1/sessions/{id}/compact``."""
    body = message_body(message, profile_name)
    for drop in ("auto_create_session", "profile_name", "turn_lease_holder", "turn_lease_ttl_seconds"):
        body.pop(drop, None)
    return body


def _json_text(value: Any) -> Optional[str]:
    if value is None or value == "":
        return None
    return value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)


def is_active(raw: Mapping[str, Any]) -> bool:
    meta = _meta(raw)
    return bool(meta.get("active", True)) and not meta.get("compacted", False)


def transcript_row(raw: Mapping[str, Any], session_id: str) -> TranscriptRow:
    """The ``TranscriptRow`` of one ``/v1/sessions/{id}/messages`` row."""
    meta = _meta(raw)
    content: JsonValue = raw.get("content")
    if meta.get(CONTENT_ENCODING_KEY) == "json" and isinstance(content, str):
        try:
            content = json.loads(content)
        except ValueError:
            pass
    if meta.get("compacted", False):
        visibility = RowVisibility.COMPACTION_ARCHIVED
    elif not meta.get("active", True):
        visibility = RowVisibility.REWOUND
    else:
        visibility = RowVisibility.ACTIVE
    stamp = epoch(raw.get("created_at"))
    tool_calls = raw.get("tool_calls")
    display_metadata = meta.get("display_metadata")
    count = raw.get("token_count")
    return TranscriptRow(
        id=MessageId(int(raw["id"])),
        session_id=SessionId(str(raw.get("session_id") or session_id)),
        role=str(raw.get("role") or "user"),
        content=content,
        timestamp=stamp if stamp is not None else 0.0,
        visibility=visibility,
        tool_call_id=_text(raw.get("tool_call_id")),
        tool_calls=tool_calls if tool_calls else None,
        tool_name=_text(raw.get("tool_name")),
        effect_disposition=_text(meta.get("effect_disposition")),
        token_count=count if isinstance(count, int) and not isinstance(count, bool) else None,
        finish_reason=_text(raw.get("finish_reason")),
        reasoning=_text(meta.get("reasoning")),
        reasoning_content=_text(meta.get("reasoning_content")),
        reasoning_details=_json_text(meta.get("reasoning_details")),
        codex_reasoning_items=_json_text(meta.get("codex_reasoning_items")),
        codex_message_items=_json_text(meta.get("codex_message_items")),
        platform_message_id=_text(meta.get("platform_message_id")),
        observed=bool(meta.get("observed")),
        compressed_summary=bool(meta.get("_compressed_summary")),
        api_content=meta.get("api_content") if isinstance(meta.get("api_content"), str) else None,
        display_kind=_text(meta.get("display_kind")),
        display_metadata=display_metadata if isinstance(display_metadata, dict) else None,
        message_uid=_text(raw.get("message_uid")),
        absorbed_message_uids=_json_text(meta.get("absorbed_message_uids")),
        tool_call_uids=_json_text(meta.get("tool_call_uids")),
        tool_call_uid=_text(meta.get("tool_call_uid")),
    )


def _opt_int(value: Any) -> Optional[int]:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return int(value)
    return None


def _parse_json_obj(value: Any) -> Any:
    if not isinstance(value, str) or not value:
        return value
    try:
        return json.loads(value)
    except ValueError:
        return value


def admission_record(raw: Mapping[str, Any]) -> AdmissionRecord:
    """Decode one control-plane ``runtime_admissions`` wire object into ``AdmissionRecord``."""
    payload = raw.get("payload")
    if isinstance(payload, str):
        payload = _parse_json_obj(payload)
    if not isinstance(payload, Mapping):
        payload = {}
    target = raw.get("target_session_id") or raw.get("session_id") or ""
    owner_epoch = _opt_int(raw.get("owner_epoch"))
    generation = _opt_int(raw.get("generation"))
    # Control plane stores 0 as sentinel for unset generation/epoch on queued rows.
    status = AdmissionStatus(str(raw.get("status") or "queued"))
    if status is AdmissionStatus.QUEUED and generation == 0:
        generation = None
    return AdmissionRecord(
        seq=_int(raw.get("seq")),
        admission_id=str(raw["admission_id"]),
        request_id=str(raw.get("request_id") or ""),
        principal_id=str(raw.get("principal_id") or ""),
        target_session_id=str(target),
        payload=dict(payload),
        intent=AdmissionIntent(str(raw.get("intent") or "queue")),
        status=status,
        outcome=_text(raw.get("outcome")),
        owner_epoch=owner_epoch,
        generation=generation,
    )


def claimed_admission(raw: Mapping[str, Any]) -> ClaimedAdmission:
    """Decode one ``POST /v1/sessions/{id}/admissions/claim`` admission object into ``ClaimedAdmission``."""
    base = admission_record(raw)
    queued_epoch = _opt_int(raw.get("queued_owner_epoch"))
    return ClaimedAdmission(
        seq=base.seq,
        admission_id=base.admission_id,
        request_id=base.request_id,
        principal_id=base.principal_id,
        target_session_id=base.target_session_id,
        payload=base.payload,
        intent=base.intent,
        status=base.status,
        outcome=base.outcome,
        owner_epoch=base.owner_epoch,
        generation=base.generation,
        transcript_mark=_int(raw.get("transcript_mark")),
        queued_owner_epoch=queued_epoch,
    )


def session_event(raw: Mapping[str, Any], session_id: str) -> SessionEvent:
    """Decode one ``/v1/sessions/{id}/events`` wire object into ``SessionEvent``."""
    payload = raw.get("payload")
    if isinstance(payload, str):
        payload = _parse_json_obj(payload)
    meta = dict(payload) if isinstance(payload, Mapping) else None
    content = raw.get("content")
    if content is None and isinstance(meta, Mapping):
        content = meta.get("content") or meta.get("message") or ""
    stamp = epoch(raw.get("timestamp") if raw.get("timestamp") is not None else raw.get("created_at"))
    return SessionEvent(
        id=_int(raw.get("id") if raw.get("id") is not None else raw.get("seq")),
        session_id=SessionId(str(raw.get("session_id") or session_id)),
        event_kind=str(raw.get("event_kind") or raw.get("event_type") or ""),
        content=str(content or ""),
        metadata=meta,
        dedupe_key=_text(raw.get("dedupe_key") or (meta.get("dedupe_key") if isinstance(meta, Mapping) else None)),
        created_at=stamp if stamp is not None else 0.0,
        acknowledged=bool(raw.get("acknowledged")),
    )


def timeline_entry(raw: Mapping[str, Any]) -> TimelineEntry:
    """Decode one ``/v1/sessions/{id}/timeline`` entry into ``TimelineEntry``."""
    stamp = epoch(raw.get("timestamp"))
    return TimelineEntry(
        row_id=MessageId(_int(raw.get("row_id") if raw.get("row_id") is not None else raw.get("id"))),
        preview=str(raw.get("preview") or ""),
        timestamp=stamp if stamp is not None else 0.0,
    )


def row_snapshot(role: str, content: Any, message_uid: Optional[str] = None) -> str:
    """Deterministic ownership snapshot digest for a persisted row."""
    encoded = json.dumps(
        {"role": role, "content": content, "uid": message_uid or ""},
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        default=str,
    ).encode("utf-8", errors="replace")
    return hashlib.sha256(encoded).hexdigest()[:16]


def dedupe_display_rows(rows: Sequence[TranscriptRow]) -> tuple[TranscriptRow, ...]:
    """Project rows for ``TranscriptView.DISPLAY``: active + compaction-archived, deduped per logical message.

    Matches the contract in ``persistence/conversation/messages.py``: rewound rows are excluded,
    compaction-archived tool rows win over a duplicate live tool row carrying the same
    ``(session_id, message_uid, timestamp)``, and otherwise when multiple rows share a
    non-empty ``message_uid`` the live row (then newest) is kept in the position of its first appearance.
    """
    visible = [r for r in rows if r.visibility is not RowVisibility.REWOUND]
    archived_tool_keys: set[tuple[str, str, float]] = set()
    for row in visible:
        if row.visibility is RowVisibility.COMPACTION_ARCHIVED and row.role == "tool" and row.message_uid:
            archived_tool_keys.add((str(row.session_id), row.message_uid, row.timestamp))

    # Track preferred row per non-empty message_uid (active preferred, else newest).
    chosen_by_uid: dict[str, TranscriptRow] = {}
    first_index_by_uid: dict[str, int] = {}
    ordered_slots: list[tuple[Optional[str], TranscriptRow]] = []
    for row in visible:
        if (
            row.visibility is RowVisibility.ACTIVE
            and row.role == "tool"
            and row.message_uid
            and (str(row.session_id), row.message_uid, row.timestamp) in archived_tool_keys
        ):
            continue
        uid = row.message_uid
        if not uid:
            ordered_slots.append((None, row))
            continue
        if uid not in chosen_by_uid:
            first_index_by_uid[uid] = len(ordered_slots)
            chosen_by_uid[uid] = row
            ordered_slots.append((uid, row))
            continue
        prev = chosen_by_uid[uid]
        # Prefer active over compaction-archived; among same visibility prefer newer id.
        if (row.visibility is RowVisibility.ACTIVE and prev.visibility is not RowVisibility.ACTIVE) or (
            row.visibility is prev.visibility and int(row.id) > int(prev.id)
        ):
            chosen_by_uid[uid] = row

    result: list[TranscriptRow] = []
    for uid, row in ordered_slots:
        result.append(chosen_by_uid[uid] if uid is not None else row)
    return tuple(result)


def conversation_message(
    row: TranscriptRow,
    *,
    include_row_ids: bool = False,
    keep_summary: bool = False,
) -> ConversationMessage:
    """Convert one ``TranscriptRow`` to the replay ``ConversationMessage`` projection."""
    tool_calls = tuple(row.tool_calls) if isinstance(row.tool_calls, (list, tuple)) and row.tool_calls else None
    absorbed_raw = _parse_json_obj(row.absorbed_message_uids)
    absorbed = tuple(str(x) for x in absorbed_raw) if isinstance(absorbed_raw, list) else ()
    tc_uids_raw = _parse_json_obj(row.tool_call_uids)
    tc_uids = tc_uids_raw if isinstance(tc_uids_raw, dict) else None
    r_details = _parse_json_obj(row.reasoning_details) if row.reasoning_details is not None else None
    codex_r = _parse_json_obj(row.codex_reasoning_items) if row.codex_reasoning_items is not None else None
    codex_m = _parse_json_obj(row.codex_message_items) if row.codex_message_items is not None else None
    data_use: tuple[str, ...] = ()
    dm = dict(row.display_metadata) if isinstance(row.display_metadata, dict) else None
    if dm and isinstance(dm.get("data_use"), list):
        data_use = tuple(str(x) for x in dm["data_use"])
    return ConversationMessage(
        role=row.role,
        content=row.content,
        db_row_snapshot=row_snapshot(row.role, row.content, row.message_uid),
        row_id=row.id if include_row_ids else None,
        message_uid=row.message_uid,
        tool_call_uids=tc_uids,
        tool_call_uid=row.tool_call_uid,
        absorbed_message_uids=absorbed,
        api_content=row.api_content,
        display_kind=row.display_kind,
        display_metadata=dm,
        data_use=data_use,
        compressed_summary=row.compressed_summary if keep_summary else False,
        timestamp=row.timestamp,
        tool_call_id=row.tool_call_id,
        tool_name=row.tool_name,
        effect_disposition=row.effect_disposition,
        tool_calls=tool_calls,
        message_id=row.platform_message_id,
        observed=row.observed,
        finish_reason=row.finish_reason,
        reasoning=row.reasoning,
        reasoning_content=row.reasoning_content,
        reasoning_details=r_details,
        codex_reasoning_items=codex_r,
        codex_message_items=codex_m,
        db_persisted=True,
        _tool_call_uid_stored=bool(row.tool_call_uid),
    )
