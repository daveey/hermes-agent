"""Original physical tail selectors in one owner-fenced transcript cut.

These are SQL-row predicates, not decoded display/conversation projections.
In particular TRIM removes ASCII space only and a content BLOB stays a BLOB.
"""
from __future__ import annotations

from ...conversation.messages import Watermark
from ...core.identity import MessageId
from .transcript_reads import TranscriptCut


def _bound_integer(value):
    integer = int(value)
    if not -(1 << 63) <= integer < (1 << 63):
        raise OverflowError('Python int too large to convert to SQLite INTEGER')
    return integer


def _text_present(value):
    # TRIM coerces BLOB to text for this predicate only, but comparison with
    # the empty string still sees its full byte length (including a NUL tail).
    # Returning the original content must neither decode nor JSON-parse it.
    if value is None:
        return False
    if isinstance(value, bytes):
        return bool(value.strip(b' '))
    return bool(value.strip(' '))


def select(ctx, session_id, operation, *, role='user', offset=0, require_text=True, message_id=None):
    if operation == 'latest_row_id':
        if not session_id or role not in {'user', 'assistant'} or offset < 0:
            return None
        offset = _bound_integer(offset)
    elif operation == 'message_role':
        if not session_id:
            return None
        message_id = _bound_integer(message_id)
    elif operation == 'active_watermark' and not session_id:
        return Watermark(last_active=None)
    cut = TranscriptCut(ctx, session_id)
    rows = [row for row in cut.rows if row['session_id'] == session_id and row['active'] == 1]
    if operation == 'active_message_ids':
        return tuple(MessageId(row['id']) for row in rows)
    if operation == 'active_watermark':
        last = max((row['id'] for row in rows), default=0)
        return Watermark(last_active=MessageId(last) if last else None)
    if operation == 'message_role':
        return next((row['role'] for row in rows if row['id'] == message_id), None)
    if operation == 'latest_conversation_role':
        return next((row['role'] for row in reversed(rows)
                     if row['role'] is not None and row['role'] not in ('session_meta', 'system')), None)
    if operation == 'latest_dialogue_message':
        return next((row['content'] for row in reversed(rows)
                     if row['role'] in ('user', 'assistant') and _text_present(row['content'])), None)
    if operation == 'latest_row_id':
        matched = [row for row in reversed(rows) if row['role'] == role
                   and (not require_text or _text_present(row['content']))]
        return MessageId(matched[offset]['id']) if offset < len(matched) else None
    raise AssertionError('unrecognized physical tail operation')
