"""What a transcript write may put in ``messages.content``: no inline base64 images, one row per submission.

``sanitize_content_for_sql`` keeps ``@image:/path`` references (the file on disk is the durable image) and
replaces large inline ``data:image/...;base64,...`` payloads with the ``[screenshot]`` marker, so a pasted or
captured screenshot never lands megabytes of base64 in ``state.db``. Small inline stubs are kept as-is.

``existing_submission_row`` makes a ``user`` append idempotent on ``display_metadata.submission_id``: a client
that retries a submit (reconnect, double-send) gets the row it already wrote instead of a duplicate turn.
"""

from __future__ import annotations

import re
from typing import Any, Optional

from session_rules.turns import _IMAGE_PART_TYPES, _image_marker

# Below this many base64 characters an inline image is a stub (tests, 1px placeholders), not a payload.
INLINE_IMAGE_MIN_B64_CHARS = 1024
_INLINE_DATA_URI_RE = re.compile(
    rf"data:image/[a-zA-Z0-9.+-]+;base64,[A-Za-z0-9+/=\r\n]{{{INLINE_IMAGE_MIN_B64_CHARS},}}")
_DATA_URI_PREFIX_RE = re.compile(r"^data:image/[a-zA-Z0-9.+-]+;base64,")
IMAGE_REF = "@image:"
SCREENSHOT = "[screenshot]"


def _scrub_text(text: str) -> str:
    if "data:image/" in text and ";base64," in text:
        return _INLINE_DATA_URI_RE.sub(SCREENSHOT, text)
    return text


def _inline_image_size(part: dict) -> Optional[int]:
    """Base64 length of an inline image part, or None when the part references its image by URL/path."""
    url = part.get("image_url")
    raw = url.get("url") if isinstance(url, dict) else url
    if isinstance(raw, str):
        match = _DATA_URI_PREFIX_RE.match(raw.strip())
        return len(raw.strip()) - match.end() if match else None
    source = part.get("source")  # Anthropic-style {"type": "image", "source": {"type": "base64", "data": ...}}
    if isinstance(source, dict) and source.get("type") == "base64" and isinstance(source.get("data"), str):
        return len(source["data"])
    return None


def sanitize_content_for_sql(content: Any) -> Any:
    """``content`` as it may be stored: unchanged unless it carries an inline base64 image that is large or
    duplicates an ``@image:`` reference, in which case a part list is projected to its text (each image part
    becomes ``[screenshot]``, or is dropped when an ``@image:`` reference already names it)."""
    if isinstance(content, str):
        return _scrub_text(content)
    if not isinstance(content, list):
        return content
    parts = [p for p in content if isinstance(p, dict)]
    has_ref = any(p.get("type") == "text" and IMAGE_REF in str(p.get("text", "")) for p in parts)
    sizes = [_inline_image_size(p) for p in parts if p.get("type") in _IMAGE_PART_TYPES]
    inline = [s for s in sizes if s is not None]
    texts_dirty = any(p.get("type") == "text" and _scrub_text(str(p.get("text", ""))) != str(p.get("text", ""))
                      for p in parts)
    if not texts_dirty and not (inline and (has_ref or max(inline) >= INLINE_IMAGE_MIN_B64_CHARS)):
        return content
    out: list[str] = []
    for p in parts:
        if p.get("type") == "text":
            out.append(_scrub_text(str(p.get("text", ""))))
        elif p.get("type") in _IMAGE_PART_TYPES and not has_ref:
            out.append(_image_marker(p))
    return "\n".join(out) if out else None


_SUBMISSION_ROW_SQL = (
    "SELECT id FROM messages WHERE session_id = ? AND role = 'user' AND active = 1 "
    "AND json_valid(display_metadata) AND json_extract(display_metadata, '$.submission_id') = ? "
    "ORDER BY id LIMIT 1")


def submission_id_of(role: str, display_metadata: Any) -> Optional[str]:
    """The client submission id a ``user`` append is keyed by, if any."""
    if role != "user" or not isinstance(display_metadata, dict):
        return None
    sub = display_metadata.get("submission_id")
    return sub if isinstance(sub, str) and sub else None


def existing_submission_row(conn, session_id: str, submission_id: Optional[str]) -> Optional[int]:
    """The active ``user`` row already written for ``submission_id`` in this session, if any."""
    if not submission_id:
        return None
    row = conn.execute(_SUBMISSION_ROW_SQL, (session_id, submission_id)).fetchone()
    return int(row[0]) if row is not None else None
