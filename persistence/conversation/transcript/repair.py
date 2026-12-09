"""Transcript version digests, owned-column sets and held-copy comparisons."""

from __future__ import annotations

import hashlib
from persistence.conversation.transcript.codec import _MESSAGE_WRITE_COLUMNS
from persistence.conversation.transcript.codec import _loaded_view_content
from session_rules.turns import ABSORBED_MESSAGE_UIDS, MESSAGE_UID, TOOL_CALL_UIDS
from typing import Any, Callable, Mapping


_NON_PAYLOAD_COLUMNS = frozenset(
    {"session_id", "role", "timestamp", "active", "display_identity", MESSAGE_UID, "tool_call_uid"})


_REPAIR_COLUMNS = tuple(c for c in _MESSAGE_WRITE_COLUMNS if c not in _NON_PAYLOAD_COLUMNS)


_METADATA_COLUMNS = frozenset(
    {"display_kind", "display_metadata", "api_content", "codex_reasoning_items", "platform_message_id"}
)


_OWNED_COLUMNS = tuple(c for c in _REPAIR_COLUMNS if c not in _METADATA_COLUMNS)


_REPLAY_COLUMNS = _OWNED_COLUMNS + ("api_content", "codex_reasoning_items")


REPLAY_SIDECARS = ("reasoning", "reasoning_content", "reasoning_details", "codex_reasoning_items", "codex_message_items")


_LIVE_MISSING_METADATA = ("display_kind", "display_metadata")


_METADATA_ONLY = "_metadata_only"


_CONTENT_ONLY = "_content_only"


def transcript_row_snapshot(row: Mapping[str, Any]) -> str:
    """Fixed-size digest of the owned (non-metadata) columns (the CAS version) of a ``SELECT *`` messages row.

    Callers pass rows read back from SQLite, never Python bind values: column affinity rewrites values on
    storage (int ``platform_message_id`` -> TEXT, float ``token_count`` -> INTEGER), so hashing bind values
    would never match the stored version. A digest rather than a row copy: the value rides on live message
    dicts, so a full copy would double transcript memory and anything that prices dict bytes.
    """
    digest = hashlib.blake2b(digest_size=16)
    for column in _OWNED_COLUMNS:
        value = row[column]
        if value is None:
            digest.update(b"N")
            continue
        if isinstance(value, (bytes, bytearray, memoryview)):
            tag, data = b"B", bytes(value)
        elif isinstance(value, str):
            tag, data = b"S", value.encode("utf-8", "surrogatepass")
        else:
            tag, data = (b"F" if isinstance(value, float) else b"I"), repr(value).encode("ascii")
        digest.update(tag + len(data).to_bytes(8, "big") + data)
    return digest.hexdigest()


_RESTORE_MAY_OMIT = (
    ("token_count", "token_count"), ("_compressed_summary", "_compressed_summary"),
    ("tool_call_uids", TOOL_CALL_UIDS), ("absorbed_message_uids", ABSORBED_MESSAGE_UIDS))


def _same_as_stored(
    msg: dict[str, Any], rows: list[Mapping[str, Any]],
    serialize_message_fn: Callable[[dict[str, Any], float], Mapping[str, Any]],
    encode_content_fn: Callable[[Any], Any], decode_content_fn: Callable[[Any], Any],
) -> bool:
    """*msg* serializes to the replayed columns of one of its uid's active *rows*: the re-handed copy, not an edit.

    The row is seen through the restore lens (``_loaded_view_content``: user/assistant text sanitized and
    stripped on load), because that is what the dict was rebuilt from; the dict's own content is never
    normalized, so text that differs after the lens is an edit and inserts.
    """
    for row in rows:
        serialized = dict(serialize_message_fn(msg, float(row["timestamp"])))
        for column, key in _RESTORE_MAY_OMIT:
            if not msg.get(key):
                serialized[column] = row[column]
        if serialized["content"] == encode_content_fn(
            _loaded_view_content(row["role"], decode_content_fn(row["content"]))
        ):
            serialized["content"] = row["content"]
        if all(row[column] == serialized[column] for column in _REPLAY_COLUMNS):
            return True
    return False


_PRUNE_FIXED_COLUMNS = frozenset({"session_id", "role", "tool_call_id", "timestamp", "active", "display_identity"})
