"""Transcript row serialization, identity and replay/display projections."""

from __future__ import annotations

import hashlib
import json
from persistence.conversation.message_rules import DATA_USE, DB_ROW_SNAPSHOT, TOOL_CALL_UID, _sanitize_surrogates, lift_data_use
from persistence.conversation.transcript.codec import _CONTENT_JSON_PREFIX, _INVALID, _MESSAGE_SCHEMA_KEYS, _MESSAGE_WRITE_COLUMNS, _json_or, _parse_tool_calls, _scrub_surrogates
from persistence.conversation.transcript.identity import _absorbed_uids_json, _restore_identity_columns, _stable_tool_key, _tool_call_uid_map, _tool_call_uid_or_none, _tool_call_uids_json, _uid_list
from persistence.conversation.transcript.ingress import sanitize_content_for_sql
from persistence.conversation.transcript.replayed_user import _canonical_replayed_user_content, _exact_replayed_user_clone_key, _find_duplicate_replayed_user_message
from persistence.conversation.transcript.codec import logger, _loaded_view_content
from session_rules.turns import COMPRESSED_SUMMARY_METADATA_KEY, INFLIGHT_TASK_RESTATEMENT, MODEL_ONLY_DISPLAY_METADATA_KEY, TOOL_CALL_UIDS, _DB_PERSISTED_MARKER as _DB_PERSISTED_MARKER_KEY, _INFLIGHT_TASK_REPLAY_HEADER, coalesce_tool_call_id, index_tool_call_uids, message_uid_or_none, mint_uid, resolve_tool_call_uid, restates_inflight_request, split_user_originated_turn
from typing import Any, Iterable, Optional
from persistence.conversation.transcript.cleanup import _strip_background_review_harness, _strip_stale_tool_call_markers
from persistence.conversation.transcript.repair import transcript_row_snapshot
from session_rules.turns import repair_message_sequence


def _encode_content(content: Any) -> Any:
    """Serialize list/dict content (multimodal parts) as a sentinel-prefixed JSON string (sqlite3 binds
    only scalars). Lone UTF-16 surrogates (unsanitized web-scraped tool results) are scrubbed here: left
    raw, sqlite3 raises UnicodeEncodeError and the session silently stops persisting. Pairs with
    :meth:`_decode_content`.

    A literal string carrying the reserved ``\\x00json:`` prefix is indistinguishable from
    stored structured content, so it is JSON-string-wrapped (decoded back verbatim on read)
    instead of written raw — a crafted import can't smuggle the marker in and have the read
    path decode attacker-chosen structure."""
    if isinstance(content, str):
        content = _sanitize_surrogates(content)
        if not content.startswith(_CONTENT_JSON_PREFIX):
            return content
        # Fall through: escape the reserved prefix by double-encoding the literal.
    elif content is None or isinstance(content, (bytes, int, float)):
        return content
    try:
        return _CONTENT_JSON_PREFIX + json.dumps(content)  # ensure_ascii escapes surrogates: bindable
    except (TypeError, ValueError):
        return _sanitize_surrogates(str(content))


def _decode_content(content: Any) -> Any:
    """Reverse :meth:`_encode_content`; returns scalars unchanged. Fail closed: a reserved-prefix
    string that isn't valid JSON (a legacy/malformed marker row) returns the raw string."""
    if isinstance(content, str) and content.startswith(_CONTENT_JSON_PREFIX):
        return _json_or(content[len(_CONTENT_JSON_PREFIX):], content,
            "Failed to decode JSON-encoded message content; returning raw string")
    return content


def _encode_display_metadata(display_metadata: Any) -> Optional[str]:
    """Serialize ``display_metadata`` for its TEXT column; an already-serialized JSON string
    (import/replace paths) is not double-encoded."""
    if not display_metadata:
        return None
    if isinstance(display_metadata, str):
        display_metadata = _json_or(display_metadata, _INVALID, "Ignoring non-JSON display metadata on write")
        if display_metadata is _INVALID:
            return None
        if not isinstance(display_metadata, dict):
            logger.warning("Ignoring non-object display metadata on write")
            return None
    elif not isinstance(display_metadata, dict):
        logger.warning("Ignoring unexpected display metadata type on write: %s", type(display_metadata).__name__)
        return None
    return json.dumps(display_metadata)


def _decode_display_metadata(raw: Any) -> Optional[dict[str, Any]]:
    """Decode a ``display_metadata`` column to a dict (never raw TEXT: the desktop does ``'task_count'
    in meta``). Pre-guard rows are double-encoded, so a second string layer is unwrapped."""
    if raw is None:
        return None
    meta = raw
    for _ in range(2):  # pre-guard rows carry a second string layer
        if isinstance(meta, str):
            meta = _json_or(meta, _INVALID, "Ignoring invalid display metadata on message row")
    if meta is _INVALID:
        return None
    if not isinstance(meta, dict):
        logger.warning("Ignoring non-object display metadata on message row")
        return None
    return meta


def _reasoning_json_text(value: Any) -> Optional[str]:
    """Serialize a structured reasoning field for its TEXT column. Strings are stored as-is: round-trips
    (get_messages -> replace_messages) hand back raw TEXT; re-dumping would double-encode it and
    reasoning-replay consumers (``isinstance(..., list)``) would drop it."""
    return None if not value else (value if isinstance(value, str) else json.dumps(value))


def _message_row_params(holder: Any, session_id: str, role: str, msg: dict[str, Any], tool_calls: Any,
    message_timestamp: float, *, keep_reasoning: bool) -> tuple:
    """Bind values for ``_INSERT_MESSAGE_SQL`` from one message dict (*tool_calls* already parsed;
    *keep_reasoning* False NULLs every reasoning column). ``platform_message_id`` falls back to
    ``message_id`` (yuanbao's message-dict convention)."""
    _str_or_none = lambda v: _scrub_surrogates(v) if isinstance(v, str) else None
    _reasoning = lambda key: msg.get(key) if keep_reasoning else None
    encoded_content = _encode_content(sanitize_content_for_sql(msg.get("content")))
    encoded_tool_calls = json.dumps(tool_calls) if tool_calls else None
    encoded_tool_name = _scrub_surrogates(msg.get("tool_name"))
    display_metadata = msg.get("display_metadata")
    if msg.get(DATA_USE) and isinstance(display_metadata, (dict, type(None))):
        # Writers that copy a fixed field list (/branch) carry the key, not display_metadata.
        display_metadata = {**(display_metadata or {}), DATA_USE: list(msg[DATA_USE])}
    display_metadata = _encode_display_metadata(display_metadata)
    identity_row = {
        "role": role, "content": encoded_content, "timestamp": message_timestamp,
        "tool_call_id": msg.get("tool_call_id"), "tool_calls": encoded_tool_calls,
        "tool_name": encoded_tool_name, "display_kind": msg.get("display_kind"),
        "display_metadata": display_metadata,
    }
    return (session_id, role, encoded_content, msg.get("tool_call_id"),
        encoded_tool_calls, encoded_tool_name,
        msg.get("effect_disposition"), message_timestamp, msg.get("token_count"), msg.get("finish_reason"),
        _scrub_surrogates(_reasoning("reasoning")), _scrub_surrogates(_reasoning("reasoning_content")),
        *(_reasoning_json_text(_reasoning(k))
          for k in ("reasoning_details", "codex_reasoning_items", "codex_message_items")),
        msg.get("platform_message_id") or msg.get("message_id"),
        1 if msg.get("observed") else 0, 1 if msg.get("_compressed_summary") else 0, 1,
        _str_or_none(msg.get("api_content")), _str_or_none(msg.get("display_kind")),
        display_metadata, _display_identity(_display_dedupe_key(holder, identity_row)),
        message_uid_or_none(msg), _absorbed_uids_json(msg),
        _tool_call_uids_json(msg), _tool_call_uid_or_none(msg))


def _stamp_tool_call_uids(msg: dict[str, Any], tool_calls: Any, batch_index: dict[str, str]) -> None:
    """Per-occurrence tool-call identity at insert: an assistant row gets a uid for every tool call that
    has none yet (``_tool_call_uids``, keyed by the effective provider id, which stays untouched); a
    tool-result row that has none is resolved through *batch_index*, the calls the same batch's
    assistant rows named. A result flushed in a later batch is resolved from the live list by the flush
    (``tool_call_uid_from_history``) or, on restore, from the preceding assistant row."""
    role = msg.get("role")
    if role == "assistant" and tool_calls:
        uids = _tool_call_uid_map(msg)
        for tc in tool_calls:
            call_id = coalesce_tool_call_id(tc)
            if call_id and call_id not in uids:
                uids[call_id] = mint_uid()  # one per provider id: a repeat in one response shares it
        if uids:
            msg[TOOL_CALL_UIDS] = uids
        index_tool_call_uids(batch_index, msg)  # this row's ids shadow any earlier occurrence's
    elif role == "user":
        batch_index.clear()  # a result never pairs across a user turn
    elif role == "tool" and _tool_call_uid_or_none(msg) is None:
        uid = resolve_tool_call_uid(batch_index, msg.get("tool_call_id"))
        if uid:
            msg[TOOL_CALL_UID] = uid


def _serialized_message_row(
    holder: Any, session_id: str, msg: dict[str, Any], message_timestamp: float
) -> dict[str, Any]:
    """Serialize one live message with the exact durable shape used by INSERT."""
    role = msg.get("role", "unknown")
    params = _message_row_params(holder,
        session_id,
        role,
        msg,
        _parse_tool_calls(msg.get("tool_calls")),
        message_timestamp,
        keep_reasoning=role == "assistant",
    )
    return dict(zip(_MESSAGE_WRITE_COLUMNS, params))


def _decoded_repair_row(holder: Any, row) -> dict[str, Any]:
    """Decode one durable row without replay dedupe, alternation repair, or content stripping."""
    msg: dict[str, Any] = {
        "role": row["role"],
        "content": _decode_content(row["content"]),
    }
    for column in ("tool_call_id", "tool_name", "effect_disposition", "token_count", "finish_reason"):
        if row[column] is not None:
            msg[column] = row[column]
    if row["tool_calls"]:
        msg["tool_calls"] = _json_or(
            row["tool_calls"], [], "Failed to deserialize repaired tool_calls, falling back to []"
        )
    if row["platform_message_id"] is not None:
        msg["message_id"] = row["platform_message_id"]
        msg["platform_message_id"] = row["platform_message_id"]
    if row["observed"]:
        msg["observed"] = True
    if row["_compressed_summary"]:
        msg["_compressed_summary"] = True
    _restore_identity_columns(row, msg)
    if row["api_content"] is not None:
        msg["api_content"] = row["api_content"]
    if row["display_kind"] is not None:
        msg["display_kind"] = row["display_kind"]
    if row["display_metadata"] is not None:
        metadata = _decode_display_metadata(row["display_metadata"])
        if metadata is not None:
            msg["display_metadata"] = metadata
    if row["role"] == "assistant":
        for column in ("reasoning", "reasoning_content"):
            if row[column] is not None:
                msg[column] = row[column]
        for column in ("reasoning_details", "codex_reasoning_items", "codex_message_items"):
            if row[column]:
                msg[column] = _json_or(
                    row[column], None, f"Failed to deserialize repaired {column}, falling back to None"
                )
    return msg


def _row_identity(role: str, content: Any, tool_call_id: Any, tool_calls: Any) -> tuple:
    """The (role, content, tool_call_id, tool_calls) columns a message writes — the identity the
    kept-prefix match compares. *content* is passed through the loader's lens first so a message
    read back from the DB matches the row it came from."""
    return (role, _encode_content(_loaded_view_content(role, content)), tool_call_id,
            json.dumps(tool_calls) if tool_calls else None)




def _display_dedupe_key(holder: Any, row) -> tuple[Any, ...]:
    """Historical display identity, including normalized live content from user handoff carriers."""
    dedupe_content = row["content"]
    if row["role"] == "user":
        handoff, live_view = split_user_originated_turn({
            "role": "user", "content": _decode_content(row["content"]),
            "display_kind": row["display_kind"],
            "display_metadata": _decode_display_metadata(row["display_metadata"])})
        if handoff is not None and live_view is not None:
            dedupe_content = _encode_content(live_view.get("content"))
    return _stable_tool_key(row) or (
        row["role"], dedupe_content, row["timestamp"], row["tool_call_id"], row["tool_calls"], row["tool_name"])


def _is_model_only_row(holder: Any, row) -> bool:
    """Python twin of :data:`DISPLAY_VISIBLE_SQL`."""
    return bool((_decode_display_metadata(row["display_metadata"]) or {}).get(MODEL_ONLY_DISPLAY_METADATA_KEY))


def _display_identity(key: tuple[Any, ...]) -> bytes:
    """Fixed-width durable identity for indexed display-generation lookup."""
    return hashlib.sha256(repr(key).encode("utf-8", "surrogatepass")).digest()


_REPLAY_FRAME_GATE = _INFLIGHT_TASK_REPLAY_HEADER.split(" \u2014", 1)[0]


_REPLAY_FRAME_SCAN = len(_INFLIGHT_TASK_REPLAY_HEADER) + 200


def _restated_uids(row) -> tuple[str, ...]:
    """The uids of the request *row* re-states after a compaction cut it mid-turn, else ``()``.

    The standalone re-statement keeps the request's uid; a carrier that took it after its end marker
    records it in ``absorbed_message_uids``. Either is a copy of the request, not a new message."""
    if row["_compressed_summary"]:
        carrier = {"role": row["role"], "content": _decode_content(row["content"]), COMPRESSED_SUMMARY_METADATA_KEY: True}
        return _uid_list(row["absorbed_message_uids"]) if restates_inflight_request(carrier) else ()
    raw, metadata = row["content"], row["display_metadata"]
    # Cheap gate first (every row passes here): a user row whose stored text (or a JSON list's first part)
    # opens with the frame, or that carries the flag.
    if row["role"] != "user" or not (
            (isinstance(raw, str) and _REPLAY_FRAME_GATE in raw[:_REPLAY_FRAME_SCAN])
            or (metadata and INFLIGHT_TASK_RESTATEMENT in metadata)):
        return ()
    restated = restates_inflight_request(
        {"role": "user", "content": _decode_content(raw), "display_metadata": _decode_display_metadata(metadata)})
    return (row["message_uid"],) if restated else ()


def _fold_summary_carrier(row, key: Any, first_by_uid: dict) -> Any:
    """The display identity both display reads give *row*, scanning rows in ``id`` order.

    A compaction carrier keeps its message's ``message_uid`` but not its content (the prior tail
    wrapped around the summary), so it is a copy of the first row with that uid: shown once. A
    re-stated in-flight request is likewise a copy of the request it repeats (#131104)."""
    uid = row["message_uid"]
    if not uid:
        return key
    restated = (first_by_uid[u] for u in _restated_uids(row) if u in first_by_uid)
    if (folded := next(restated, None)) is not None:
        return folded
    if row["_compressed_summary"]:
        return first_by_uid.get(uid, key)
    first_by_uid.setdefault(uid, key)
    return key


def _dedupe_display_generations(holder: Any, rows, *, drop_removed: bool = False,
                                first_ids: Optional[dict] = None):
    """Collapse compaction generations so each logical message appears once (the protected tail is copied
    into each generation: same role/content/timestamp, different ``active``/id); prefer the live row, then
    the newest. The ONE definition every display projection shares. *rows* must be ordered by ``id``.

    *drop_removed*: *rows* also hold the removed rows (``active=0, compacted=0``: rewound, or replaced by a
    newer copy) and ``compacted``. A message whose newest copy is removed is not shown, so a rewind in a
    compression child never brings back the parent's copy. Copies share the display key or ``message_uid``
    (a micro-compaction merge also stands for the rows it absorbed). *first_ids* gets each kept row's id ->
    its message's first durable row id, a removed copy's included (a carried tail's superseded original):
    the key no compaction or rotation moves."""
    seen: dict[tuple[Any, ...], Any] = {}
    first_id: dict[tuple[Any, ...], int] = {}
    uid_key: dict[Any, tuple[Any, ...]] = {}  # message_uid -> the display key of its first copy
    removed: dict[Any, bool] = {}  # copy identity -> its newest copy is removed (rows come in id order)
    identities: dict[tuple[Any, ...], list[Any]] = {}
    removed_ts: set[Any] = set()
    removed_first: dict[Any, int] = {}  # copy identity -> its first removed row (rows come in id order)
    rows = rows if isinstance(rows, list) else list(rows)
    later_copies = later_tool_copy_ids(holder, rows)  # a compacted tool result paints once, as its original
    if drop_removed:
        # Every display key carries the row's timestamp third, so a live row can share a removed row's identity
        # only at one of the removed rows' timestamps; hash just those (a sha256 per live row cost a warm
        # 30k-row resume ~0.17 s, RT-39). No removed row at all: nothing can hide a copy.
        removed_ts = {row["timestamp"] for row in rows if not row["active"] and not row["compacted"]}
        drop_removed = bool(removed_ts)
    for row in rows:
        copies, key = None, None
        if drop_removed:
            # A removed row is read without its body (``_removed_identity_rows``): its stored display identity.
            gone = not row["active"] and not row["compacted"]
            stored = row["display_identity"] if gone else None
            key = None if stored else _display_dedupe_key(holder, row)
            hashed = stored or (_display_identity(key) if key is not None and (
                gone or row["timestamp"] in removed_ts) else None)
            copies = [*((hashed,) if hashed else ()), *(
                ("uid", uid) for uid in (row["message_uid"], *_uid_list(row["absorbed_message_uids"])) if uid)]
            removed.update(dict.fromkeys(copies, gone))
            if gone:
                for copy in copies:
                    removed_first.setdefault(copy, row["id"])
                continue
        if _is_model_only_row(holder, row) or row["id"] in later_copies:
            continue
        key = key or _display_dedupe_key(holder, row)
        # Only the summary carrier folds by uid: other rewritten copies (a pruned tool stub) must keep
        # their archived original visible.
        key = _fold_summary_carrier(row, key, uid_key)
        cur = seen.get(key)
        if cur is None or (row["active"], row["id"]) > (cur["active"], cur["id"]):
            seen[key] = row
            identities[key] = copies
        first_id[key] = min(first_id.get(key, row["id"]), row["id"])
    # Order by the logical message's FIRST row, not the chosen representative's: a protected-tail
    # copy in a newer generation has a higher id than messages emitted after the original.
    keys = sorted(seen, key=first_id.__getitem__)
    if drop_removed:
        keys = [key for key in keys if not any(removed[copy] for copy in identities[key])]
    if first_ids is not None:
        first_ids.update((seen[key]["id"], min([first_id[key], *(
            removed_first[copy] for copy in identities[key] or () if copy in removed_first)])) for key in keys)
    return [seen[key] for key in keys]


def _row_to_message_dict(holder: Any, row, *, warn_context: str, summary_flag: bool) -> dict[str, Any]:
    """``dict(row)`` with content/tool_calls/display_metadata decoded; *summary_flag* keeps
    ``_compressed_summary`` only as ``True``."""
    msg = dict(row)
    msg.pop("display_identity", None)
    msg.pop("display_order", None)
    if summary_flag and msg.pop("_compressed_summary", 0):
        msg["_compressed_summary"] = True
    msg["content"] = _decode_content(msg["content"])
    if msg.get("tool_calls"):
        msg["tool_calls"] = _json_or(
            msg["tool_calls"], [], f"Failed to deserialize tool_calls in {warn_context}, falling back to []")
    if msg.get("display_metadata") is not None:
        msg["display_metadata"] = _decode_display_metadata(msg["display_metadata"])
    # A `SELECT *` picks up every column, including any BLOB added to the schema later; the
    # JSON encoder that serves these dicts over HTTP fails outright on raw bytes. Drop them
    # here, once, rather than needing a new named pop for each future binary column. Known
    # columns are exempt: popping `content` because a row holds bytes turns a decode problem
    # into a KeyError for every msg["content"] reader downstream.
    for key, value in list(msg.items()):
        if key not in _MESSAGE_SCHEMA_KEYS and isinstance(value, (bytes, bytearray)):
            msg.pop(key)
    return msg


def _dedupe_replayed_user(holder: Any, messages, msg, exact_user_clones) -> tuple[bool, Any]:
    """Ancestor-lineage dedupe of one decoded user *msg* -> ``(skip, exact_clone_key)``. Rotation
    column-clones the concurrent tail into the child, so copies need not be adjacent: the exact
    ``(timestamp, canonical content)`` clone index is checked first, then the adjacent heuristic. A
    rotated child carrier wins over the ancestor copy."""
    canonical_content = _canonical_replayed_user_content(msg)[0]
    exact_clone_key = _exact_replayed_user_clone_key(msg.get("timestamp"), canonical_content)
    previous_exact = exact_user_clones.get(exact_clone_key) if exact_clone_key is not None else None
    duplicate = None
    if previous_exact is not None:
        previous_index = next((i for i, candidate in enumerate(messages) if candidate is previous_exact), None)
        if previous_index is not None:
            duplicate = (previous_index, True)
    if duplicate is None:
        duplicate = _find_duplicate_replayed_user_message(messages, msg)
    if duplicate is None:
        return False, exact_clone_key
    duplicate_index, prefer_current = duplicate
    if prefer_current:
        messages.pop(duplicate_index)
    return not prefer_current, exact_clone_key


def _rows_to_conversation(holder: Any, rows, *, session_id: str, include_ancestors: bool, repair_alternation: bool,  # health: allow CC -- one pass decodes, dedupes and repairs
                          include_row_ids: bool = False,
                          include_summary_markers: bool = False) -> list[dict[str, Any]]:
    """Decode fetched rows (ordered by id, pre-filtered) into OpenAI format, stable key order. Every dict is
    stamped ``_DB_PERSISTED_MARKER_KEY`` (born durable) so an identity-losing handoff never re-appends the
    transcript on flush. Unaddressed live-replay projections also carry the stored-row CAS digest: if a later rewrite
    loses its physical ``_row_id``, logical ``message_uid`` can recover the row without guessing by
    mutable payload while the digest still fences a concurrent winner. ``_row_id`` is opt-in (gateway
    reactions); reasoning restored on assistant rows only; ``api_content`` VERBATIM (no sanitize/strip)
    so replay keeps the provider prompt cache byte-stable."""
    # Only the unaddressed live replay gets the digest: row-addressed loaders (include_row_ids) keep the
    # legacy resumed-dict path, whose rewrite never re-writes columns the projection does not decode
    # (a CAS-match rewrite of a resumed row would otherwise null token_count).
    stamp_snapshot = repair_alternation and not include_row_ids
    messages = []
    exact_user_clones: dict[tuple[Any, str], dict[str, Any]] = {}
    tool_uid_index: dict[str, str] = {}  # pairing-id variant -> uid, from the assistant rows indexed so far
    # Assistant rows since the last user row not yet indexed: only a result without a stored uid (an older
    # build's) needs the index, so rows this build wrote never pay for it. Indexed in order: same shadowing.
    unindexed_tool_owners: list[dict[str, Any]] = []
    for row in rows:
        content = _loaded_view_content(row["role"], _decode_content(row["content"]))
        # Underscore-prefixed like ``_row_id``: transports strip it before the wire; compression's
        # assembly copies strip it so rotated child handoffs still flush (_fresh_compaction_message_copy).
        msg = {"role": row["role"], "content": content, _DB_PERSISTED_MARKER_KEY: True}
        if stamp_snapshot:
            msg[DB_ROW_SNAPSHOT] = transcript_row_snapshot(row)
        # Born durable (#92231): this dict is materialized FROM a durable row, so stamp the persistence
        # marker at the source instead of relying on every restore caller to thread the loaded list back
        # through a flush as ``conversation_history=`` — any identity-losing handoff (compression's
        # durable-snapshot adoption, incremental persists with no history arg) would otherwise re-append
        # the ENTIRE transcript on flush.
        if include_row_ids and row["id"] is not None:
            msg["_row_id"] = row["id"]
        # The durable identity is part of the message, like ``timestamp``: restored on EVERY projection
        # (ACP, gateway, CLI, TUI, compression adoption), never opt-in like ``_row_id``.
        _restore_identity_columns(row, msg)
        msg.update((col, row[col]) for col in ("api_content", "display_kind") if row[col])
        if row["display_metadata"] and (decoded := _decode_display_metadata(row["display_metadata"])) is not None:
            msg["display_metadata"] = decoded
            lift_data_use(msg)
        if include_summary_markers and row["_compressed_summary"]:
            msg["_compressed_summary"] = True
        msg.update(
            (col, row[col]) for col in ("timestamp", "tool_call_id", "tool_name", "effect_disposition") if row[col])
        if row["tool_calls"]:
            msg["tool_calls"] = _json_or(
                row["tool_calls"], [], "Failed to deserialize tool_calls in conversation replay, falling back to []")
        if row["platform_message_id"]:  # platform-side id exposed as ``message_id`` (JSONL transcript compat)
            msg["message_id"] = row["platform_message_id"]
        if row["observed"]:
            msg["observed"] = True
        if row["role"] == "assistant":
            msg.update((col, row[col]) for col in ("finish_reason", "reasoning") if row[col])
            if row["reasoning_content"] is not None:
                msg["reasoning_content"] = row["reasoning_content"]
            msg.update(
                (col, _json_or(row[col], None, f"Failed to deserialize {col}, falling back to None"))
                for col in ("reasoning_details", "codex_reasoning_items", "codex_message_items") if row[col])
            if msg.get("tool_calls"):
                unindexed_tool_owners.append(msg)
        elif row["role"] == "user":
            tool_uid_index.clear()  # a result never pairs across a user turn
            unindexed_tool_owners.clear()
        elif row["role"] == "tool" and not row["tool_call_uid"] and row["tool_call_id"]:
            # No stored uid (a result appended by an older build or a lone append): the one its assistant
            # row named. Rows are read in id order, so the call always precedes its result. Provider ids
            # repeat: a later row's calls shadow an earlier occurrence's, and a row without a map (an older
            # writer's) leaves its results unpaired rather than mispaired.
            for owner in unindexed_tool_owners:
                index_tool_call_uids(tool_uid_index, owner)
            unindexed_tool_owners.clear()
            if tool_uid := resolve_tool_call_uid(tool_uid_index, row["tool_call_id"]):
                msg[TOOL_CALL_UID] = tool_uid
        if include_ancestors:
            skip, exact_clone_key = _dedupe_replayed_user(holder, messages, msg, exact_user_clones)
            if skip:
                continue
            if exact_clone_key is not None:
                exact_user_clones[exact_clone_key] = msg
        messages.append(msg)
    # Defense-in-depth: strip a background-review harness turn (older builds shared the parent's
    # session_id) plus its curator reply, and bare tool-call marker content ("[memory]") persisted as an answer.
    messages = _strip_stale_tool_call_markers(_strip_background_review_harness(messages))
    if repair_alternation and messages:
        repaired = repair_message_sequence(None, messages)
        if repaired:
            logger.info("Repaired %d message-alternation violation(s) while "
                "restoring session %s — durable transcript kept them, "
                "see repair_message_sequence", repaired, session_id)
    return messages


def later_tool_copy_ids(db: Any, rows: Iterable[Any]) -> set[int]:
    """Python twin of :func:`not_a_later_tool_copy_sql` over display-set *rows*: the ids it skips.
    Empty when the rows carry no slot (``display_order``) or archive flag (``compacted``)."""
    tools = [row for row in rows if row["role"] == "tool"]
    if not tools or "compacted" not in tools[0].keys():
        return set()
    candidates = [row for row in tools if row["active"] or row["compacted"]]
    if not candidates or "display_order" not in candidates[0].keys():
        return set()

    def owner(row):
        return row["session_id"], row["message_uid"], row["timestamp"]

    first_slot: dict[Any, int] = {}
    for row in candidates:
        slot = row["display_order"]
        if row["message_uid"] and slot is not None and not row["active"] and not _is_model_only_row(db, row):
            first_slot[owner(row)] = min(first_slot.get(owner(row), slot), slot)
    return {row["id"] for row in candidates if row["message_uid"] and row["display_order"] is not None
            and first_slot.get(owner(row), row["display_order"]) < row["display_order"]}
