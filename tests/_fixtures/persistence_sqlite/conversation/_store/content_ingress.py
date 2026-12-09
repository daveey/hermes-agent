"""What a transcript write may put in ``messages.content``: no inline base64 images, one row per submission.

``sanitize_content_for_sql`` keeps ``@image:/path`` references (the file on disk is the durable image) and
replaces large inline ``data:image/...;base64,...`` payloads with the ``[screenshot]`` marker, so a pasted or
captured screenshot never lands megabytes of base64 in ``state.db``. Small inline stubs are kept as-is.

``existing_submission_row`` makes a ``user`` append idempotent on ``display_metadata.submission_id``: a client
that retries a submit (reconnect, double-send) gets the row it already wrote instead of a duplicate turn.
"""

from __future__ import annotations

from typing import Optional


# Below this many base64 characters an inline image is a stub (tests, 1px placeholders), not a payload.


_SUBMISSION_ROW_SQL = (
    "SELECT id FROM messages WHERE session_id = ? AND role = 'user' AND active = 1 "
    "AND json_valid(display_metadata) AND json_extract(display_metadata, '$.submission_id') = ? "
    "ORDER BY id LIMIT 1")


def existing_submission_row(conn, session_id: str, submission_id: Optional[str]) -> Optional[int]:
    """The active ``user`` row already written for ``submission_id`` in this session, if any."""
    if not submission_id:
        return None
    row = conn.execute(_SUBMISSION_ROW_SQL, (session_id, submission_id)).fetchone()
    return int(row[0]) if row is not None else None