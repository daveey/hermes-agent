"""Original lineage flags: pure source-row selection and one joined CP commit.

The SQL lineage selector is two directional closures from the requested row,
not root-to-tip traversal and not a flood through the ancestor's siblings.
"""
from __future__ import annotations

import copy
import time
from typing import Literal, overload

from ...conversation.sessions import ArchiveChange, CANONICAL_BOT_CHAT_TITLE, RECOVERABLE_END_REASONS
from ...core.errors import AuthorityRefusal, PermanentStoreError
from ...core.identity import SessionId
from .._runtime_physical import observation
from .._worker_graph_rows import bad, clocks
from .original_compression import _marker
from .subagent_rows import text_affinity
from .transaction import CoordinationClient, proven_conflict
from .transcript_edit import PATH, cell, prepare

WRITE = 'runtime/sessions/flags/replace'


def continuation(parent, child):
    # JSON1 accepts UTF-8 JSON BLOBs. Decode only for the predicate; retain the
    # original storage class and bytes in the proposal.
    if isinstance(child['model_config'], bytes):
        child = child | dict(model_config=child['model_config'].decode('utf-8', errors='surrogateescape'))
    return (parent['end_reason'] == 'compression' and child['source'] != 'tool'
            and all(text_affinity(_marker(child, key) if _marker(child, key) is not None else '') != parent['id']
                    for key in ('_branched_from', '_delegate_from', '_reset_from')))


def lineage(rows, sid):
    ancestors, pending = {sid}, [sid]
    while pending:
        child = rows.get(pending.pop())
        parent = rows.get(child['parent_session_id']) if child is not None else None
        if parent is not None and parent['id'] not in ancestors and continuation(parent, child):
            ancestors.add(parent['id']); pending.append(parent['id'])
    descendants, pending = {sid}, [sid]
    while pending:
        parent = rows.get(pending.pop())
        if parent is None:continue
        for child in rows.values():
            if child['parent_session_id'] == parent['id'] and child['id'] not in descendants and continuation(parent, child):
                descendants.add(child['id']); pending.append(child['id'])
    # UPDATE ... RETURNING uses the physical session row scan, not graph order.
    return tuple(key for key in rows if key in ancestors | descendants)


def reduce(rows, sid, operation, value, notify=True, messages=()):
    ids = lineage(rows, sid)
    if operation == 'recover':
        from .original_compression import CompressionCut, _COLUMNS
        from ...sqlite.conversation._store.compression import _walk_compression_chain
        row = rows.get(sid)
        if not row or not row['archived']:return False
        projected = [{k:r[k] for k in _COLUMNS} for r in rows.values()]
        for candidate in projected:
            if isinstance(candidate['model_config'], bytes):
                candidate['model_config'] = candidate['model_config'].decode('utf-8', errors='surrogateescape')
        cut = CompressionCut(projected,
            [dict(session_id=r['session_id'], timestamp=r['timestamp']) for r in messages])
        def step(key):
            child = cut.step(key)
            return {'id':child} if child is not None else None
        chain = _walk_compression_chain(sid, step)
        tip = rows.get(chain[-1] if chain else sid, row)
        if tip['end_reason'] not in RECOVERABLE_END_REASONS:return False
        for key in ids:rows[key].update(archived=0, auto_archived=0)
        tip.update(ended_at=None, end_reason=None)
        return True
    if operation == 'archive':
        prior = rows.get(sid)
        newly = bool(value and ids and prior is not None and not prior['archived'])
        for key in ids:rows[key].update(archived=int(value), auto_archived=0)
        held = [key for key in ids if rows[key]['title'] == CANONICAL_BOT_CHAT_TITLE]
        if value and held:
            for key in ids:
                rows[key]['hidden'] = 0
                if rows[key]['end_reason'] in RECOVERABLE_END_REASONS:rows[key]['end_reason'] = None
            for key in held:rows[key].update(title=None, title_source=None)
        return ArchiveChange(changed=bool(ids), archived_ids=tuple(SessionId(key) for key in ids) if newly and notify else ())
    column = {'pin': 'pinned', 'hide': 'hidden', 'read': 'last_read_at'}[operation]
    for key in ids:rows[key][column] = value if operation == 'read' else int(value)
    if operation == 'pin' and value:
        prior = rows.get(sid)
        if not (prior and prior['hidden'] and prior['title'] == CANONICAL_BOT_CHAT_TITLE):
            for key in ids:rows[key]['hidden'] = 0
    return bool(ids)


@overload
def change(ctx, sid, operation: Literal['archive'], value, *, notify=True) -> ArchiveChange: ...


@overload
def change(ctx, sid, operation: Literal['pin', 'hide', 'read', 'recover'], value, *, notify=True) -> bool: ...


def change(ctx, sid, operation, value, *, notify=True):
    ctx.require_writable()
    if ctx.coordination_owner is None:raise PermanentStoreError('Physical session flags require the existing owner')
    client = CoordinationClient(ctx.transport, ctx.coordination_owner)
    # Time is a caller input, not sampled afresh on conflict or unknown outcomes.
    if operation == 'read':value = time.time() if value else 0.
    for attempt in range(4):
        epoch = observation(ctx)['epoch']
        if epoch is None:raise AuthorityRefusal('stale_epoch')
        reply = client.call(PATH+'read', session_id=sid, epoch=epoch)
        revisions, state = prepare(reply)
        before = copy.deepcopy(state.sessions)
        result = reduce(state.sessions, sid, operation, value, notify, state.messages)
        ctx.require_writable()
        if before == state.sessions:return result
        try:
            ack = client.call(WRITE, session_id=sid, epoch=epoch, operation=operation,
                expected_revisions=revisions, expected_cut=reply['cut'],
                sessions=[{k:cell(v) for k,v in row.items()} for row in state.sessions.values()],
                messages=[{k:cell(v) for k,v in row.items()} for row in state.messages])
            if type(ack) is not dict or ack.keys() != {'revisions'} or clocks(ack['revisions']) != revisions | dict(authority=revisions['authority']+1):
                raise bad()
        except AuthorityRefusal as exc:
            if attempt == 3 or not proven_conflict(exc):raise
            continue
        return result
    raise AssertionError('unreachable bounded session flag conflict retry')
