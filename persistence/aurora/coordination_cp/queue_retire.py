"""Never-drained queue rows: one original transcript CAS, no row deletion.

Retirement is deliberately independent of turn/compression leases: it is the
original mount-time UPDATE, not a destructive transcript replacement. Session
counters, end stamps, physical message sequence and all lease rows stay intact.
"""

from __future__ import annotations

from ...conversation.messages import QUEUED_PROMPT_METADATA_KEY
from .json_extract import extract
from .transcript_edit import run
from .transcript_rows import remove


def marked(raw):
    try:
        # JSON1 accepts JSON BLOBs, including unrelated malformed UTF-8 inside
        # string tokens. Predicate decoding must not alter retained source bytes.
        if isinstance(raw, bytes):
            raw = raw.decode("utf-8", errors="surrogateescape")
        value = extract(raw, QUEUED_PROMPT_METADATA_KEY, strict=True)
    except (ValueError, TypeError, UnicodeError, RecursionError):
        return False
    # No affinity on json_extract's result: JSON string "1" is NOT numeric 1.
    return type(value) in (bool, int, float) and value == 1


def retire(ctx, sid):
    def reduce(state):
        count = 0
        for row in state.messages:
            if (
                row["session_id"] == sid
                and row["role"] == "user"
                and row["active"] == 1
                and marked(row["display_metadata"])
            ):
                remove(state, row, archive=True)
                count += 1
        return count

    return run(ctx, sid, reduce, on_missing=lambda state: 0)