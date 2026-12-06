"""Original prompt timeline/page projection, from one physical transcript cut.

Unlike a display transcript read these operations never initialize an index.
Their legacy grouping and user-only eligibility are deliberately separate.
"""
from __future__ import annotations

from session_rules.turns import MODEL_ONLY_DISPLAY_METADATA_KEY, split_user_originated_turn

from ...conversation.messages import PromptPage, SessionTimeline, TimelineEntry
from ...core.identity import MessageId
from ...sqlite.conversation import messages as public
from ...sqlite.conversation._store import messages as codec
from ...sqlite.conversation._store.timeline import _prompt_preview
from .json_extract import extract
from .original_compression import _order


def visible(row):
    try:
        raw = row['display_metadata']
        if isinstance(raw, bytes):
            raw = raw.decode('utf-8', errors='surrogateescape')
        value = extract(raw, MODEL_ONLY_DISPLAY_METADATA_KEY, strict=True)
    except (ValueError, TypeError):
        value = None
    return value is None or type(value) in (int, float, bool) and value == 0


def later_tools(rows):
    # SQL's IS NOT NULL includes empty uid, while equality never matches NULL
    # timestamps. Do not substitute the Python display-conversation helper.
    first = {}
    for row in rows:
        if (row['role'] == 'tool' and row['message_uid'] is not None and row['timestamp'] is not None
                and row['display_order'] is not None and row['active'] == 0 and row['compacted'] == 1):
            key = row['session_id'], row['message_uid'], row['timestamp']
            slot = _order(row['display_order'])
            first[key] = min(slot, first.get(key, slot))
    return {row['id'] for row in rows if row['role'] == 'tool' and row['message_uid'] is not None
            and row['timestamp'] is not None and row['display_order'] is not None
            and first.get((row['session_id'], row['message_uid'], row['timestamp']), _order(row['display_order']))
            < _order(row['display_order'])}


def display_rows(cut, session_id, *, users_only=False):
    rows = [row for row in cut.rows if row['session_id'] == session_id
            and (row['active'] == 1 or row['compacted'] == 1) and visible(row)]
    eligible = [row for row in rows if not users_only or row['role'] == 'user']
    indexed = all(row['display_order'] is not None and row['display_identity'] is not None for row in eligible)
    groups = {}
    if indexed:
        later = later_tools(rows)
        candidates = [row for row in rows if row['id'] not in later]
        allowed = {row['display_order'] for row in eligible if row['id'] not in later}
        for row in candidates:
            slot = row['display_order']
            if slot not in allowed:
                continue
            old = groups.get(slot)
            if old is None or (_order(row['active']), row['id']) > (_order(old['active']), old['id']):
                groups[slot] = row
    else:
        # Legacy SQL partition is raw content except normalized user carriers;
        # it does not use stable tool identity or summary/UID folding.
        for row in eligible:
            content = row['content']
            if row['role'] == 'user':
                handoff, live = split_user_originated_turn(dict(role='user', content=codec._decode_content(content),
                                                               display_kind=row['display_kind']))
                if handoff is not None and live is not None:
                    content = codec._encode_content(live.get('content'))
            key = (row['role'], content, row['timestamp'], row['tool_call_id'], row['tool_calls'], row['tool_name'])
            if key not in groups:
                groups[key] = (row['id'], row)
            else:
                first, old = groups[key]
                if (_order(row['active']), row['id']) > (_order(old['active']), old['id']):
                    groups[key] = (first, row)
        return sorted(groups.values(), key=lambda pair: pair[0])
    return sorted(groups.items(), key=lambda pair: _order(pair[0]))


def preview(row):
    return _prompt_preview(None, row['content'], row['display_kind'], row['_compressed_summary'], row['display_metadata'])


def prompt_page(cut, session_id, row_id, limit):
    anchor = next((row for row in cut.rows if row['id'] == row_id and row['session_id'] == session_id
                   and row['role'] == 'user' and (row['active'] == 1 or row['compacted'] == 1)), None)
    if anchor is None or not preview(anchor):
        return None
    rows = display_rows(cut, session_id)
    index = next((i for i, (_, row) in enumerate(rows) if row['id'] == row_id), None)
    if index is None:
        return None
    page = rows[index:] if limit < 0 else rows[index:][:limit]
    messages = tuple(public._transcript_row(codec._row_to_message_dict(None, row,
        warn_context='physical prompt page', summary_flag=True)) for _, row in page)
    return PromptPage(messages=messages, row_id=MessageId(row_id), limit=limit, returned=len(page),
                      offset=index, total=len(rows), has_older=index > 0, has_newer=index+len(page) < len(rows))


def timeline(cut, session_id, limit, after_row_id):
    rows = [(slot, row, preview(row)) for slot, row in display_rows(cut, session_id, users_only=True)]
    eligible = [(slot, row, text) for slot, row, text in rows if text]
    after = [item for item in eligible if _order(item[0]) > _order(after_row_id)]
    selected = after if limit+1 < 0 else after[:limit+1]
    more = len(selected) > limit
    page = selected[:limit]
    if more and not page:
        from .._worker_graph_rows import bad
        raise bad()
    return SessionTimeline(entries=tuple(TimelineEntry(row_id=MessageId(row['id']), preview=text,
                           timestamp=row['timestamp']) for _, row, text in page),
        limit=limit, after_row_id=after_row_id, returned=len(page), total=len(eligible),
        has_more=more, next_cursor=page[-1][0] if more and page else None)
