"""Title mutations over the physical originals; one closed four-clock commit."""
from __future__ import annotations

import copy

from ...conversation.sessions import CANONICAL_BOT_CHAT_TITLE, CanonicalTitleLocked, TitleConflict, TitleSource, sanitize_title
from ...core.errors import AuthorityRefusal, PermanentStoreError
from ...core.identity import SessionId
from .._runtime_physical import observation
from .._worker_graph_rows import bad, clocks
from .original_compression import CompressionCut, _COLUMNS
from .session_flags import continuation
from .transaction import CoordinationClient, proven_conflict
from .transcript_edit import PATH, cell, prepare

WRITE = 'runtime/sessions/titles/replace'
RANK = {'derived': 0, 'llm': 1, 'user': 2}


def tip(rows, messages, sid):
    from ...sqlite.conversation._store.compression import _walk_compression_chain
    projected = [{k:r[k] for k in _COLUMNS} for r in rows.values()]
    for row in projected:
        if isinstance(row['model_config'], bytes):
            row['model_config'] = row['model_config'].decode('utf-8', errors='surrogateescape')
    cut = CompressionCut(projected,
        [dict(session_id=r['session_id'], timestamp=r['timestamp']) for r in messages])
    def step(current):
        child = cut.step(current)
        return {'id':child} if child is not None else None
    chain = _walk_compression_chain(sid, step)
    return chain[-1] if chain else sid


def ancestor(rows, parent_id, sid):
    seen = {sid}
    while (child := rows.get(sid)) is not None:
        parent = rows.get(child['parent_session_id'])
        if parent is None or not continuation(parent, child) or parent['id'] in seen:return False
        if parent['id'] == parent_id:return True
        sid = parent['id']; seen.add(sid)
    return False


def resolve(rows, messages, sid, title):
    conflict = next((r for key,r in rows.items() if key != sid and r['title'] == title), None)
    if conflict is None:return
    if ancestor(rows, conflict['id'], sid):
        conflict['title'] = None
        return
    from ...sqlite.conversation._store.titles import bot_chat_title_released
    last = rows.get(tip(rows, messages, conflict['id']), conflict)
    retired = title == CANONICAL_BOT_CHAT_TITLE and bot_chat_title_released(
        conflict['archived'], conflict['auto_archived'], last['end_reason'])
    ghost = (conflict['message_count'] == 0 and conflict['ended_at'] is not None and conflict['archived'] == 0
        and not any(m['session_id'] == conflict['id'] for m in messages))
    if retired or ghost and not conflict['hidden']:
        conflict.update(title=None, title_source=None)
        return
    raise TitleConflict(title, SessionId(conflict['id']))


def reduce(rows, messages, sid, operation, title, source):
    row = rows.get(sid)
    if row is None:return False
    if operation == 'source':
        if row['title'] is None:return False
        row['title_source'] = source
        return True
    if operation == 'retitle':
        if row['title'] != CANONICAL_BOT_CHAT_TITLE:return False
        # This public escape hatch is intentionally not the sanitizing rename.
        # SQLite's unique index refuses an occupied title, without ghost transfer.
        held = next((r for k,r in rows.items() if k != sid and title is not None and r['title'] == title), None)
        if held is not None:raise TitleConflict(title, SessionId(held['id']))
        row.update(title=title, title_source='user', hidden=0)
        return True
    if row['title'] == CANONICAL_BOT_CHAT_TITLE and row['hidden'] and title != CANONICAL_BOT_CHAT_TITLE:
        if operation == 'title':raise CanonicalTitleLocked(SessionId(sid))
        return False
    # Pre-provenance NULL belongs to the legacy manual-title era, not rank zero.
    # Match _title_rank without converting retained source cells or importing SQL.
    rank = RANK['user'] if row['title_source'] is None else RANK.get(str(row['title_source']), 0)
    if operation == 'auto' and row['title'] is not None and rank >= RANK[source]:return False
    if title:resolve(rows, messages, sid, title)
    row.update(title=title, title_source=source if title else None)
    return True


def change(ctx, sid, operation, title=None, source=TitleSource.USER):
    ctx.require_writable()
    if ctx.coordination_owner is None:raise PermanentStoreError('Physical title mutation requires the existing owner')
    source = source.value
    if operation == 'auto' and source not in ('derived', 'llm'):raise ValueError('invalid automatic title source')
    if operation in ('title', 'auto'):title = sanitize_title(title)
    client = CoordinationClient(ctx.transport, ctx.coordination_owner)
    for attempt in range(4):
        epoch = observation(ctx)['epoch']
        if epoch is None:raise AuthorityRefusal('stale_epoch')
        reply = client.call(PATH+'read', session_id=sid, epoch=epoch)
        revisions, state = prepare(reply)
        before = copy.deepcopy(state.sessions)
        result = reduce(state.sessions, state.messages, sid, operation, title, source)
        ctx.require_writable()
        if before == state.sessions:return result
        try:
            ack = client.call(WRITE, session_id=sid, epoch=epoch, operation=operation,
                expected_revisions=revisions, expected_cut=reply['cut'],
                **({'auto_source': source} if operation == 'auto' else {}),
                sessions=[{k:cell(v) for k,v in row.items()} for row in state.sessions.values()],
                messages=[{k:cell(v) for k,v in row.items()} for row in state.messages])
            if type(ack) is not dict or ack.keys() != {'revisions'} or clocks(ack['revisions']) != revisions | dict(authority=revisions['authority']+1):raise bad()
        except AuthorityRefusal as exc:
            if attempt == 3 or not proven_conflict(exc):raise
            continue
        return result
    raise AssertionError('unreachable bounded physical title conflict retry')
