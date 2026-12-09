"""Session-only reducers over a bounded original record CAS.

No transcript or worker snapshot enters this path; unknown publication outcomes
escape without rereading or replay. The server retains the four-clock writer fence.
"""
from __future__ import annotations

import copy
from types import SimpleNamespace

from ...core.errors import AuthorityRefusal, PermanentStoreError, StoreUnavailable, TransientStoreError
from .._runtime_physical import observation
from .._worker_graph_rows import bad, clocks
from .original_cells import scalar
from .session_records import _KEYS
from .transcript_edit import cell, digest
from .transaction import CONFLICT_ATTEMPTS, CoordinationClient, proven_conflict, retry_conflict

PATH = 'runtime/transcript/edit/session/'


def prepare(reply, sid):
    if type(reply) is not dict or reply.keys() != {'session', 'revisions', 'cut'}:
        raise bad()
    revisions = clocks(reply['revisions'])
    wire = reply['session']
    if digest(wire) != reply['cut']:
        raise bad()
    if wire is None:
        return revisions, None
    if type(wire) is not dict or wire.keys() != _KEYS:
        raise bad()
    row = {key: scalar(value) for key, value in wire.items()}
    if row['id'] != sid or type(row['source_row_order']) is not int:
        raise bad()
    return revisions, row


def run(ctx, session_id, reduce, *, on_missing=None, operation):
    ctx.require_writable()
    if ctx.coordination_owner is None:
        raise PermanentStoreError('Physical session patch requires the existing owner')
    client = CoordinationClient(ctx.transport, ctx.coordination_owner)
    for attempt in range(CONFLICT_ATTEMPTS):
        try:
            epoch = observation(ctx)['epoch']
            if epoch is None:
                raise AuthorityRefusal('stale_epoch')
            reply = client.call(PATH+'read', session_id=session_id, epoch=epoch)
        except (StoreUnavailable, TransientStoreError, TimeoutError) as exc:
            exc.transcript_retry_safe = True
            raise
        except AuthorityRefusal as exc:
            if exc.reason in {'storage_unavailable', 'revision_conflict'}:
                exc.transcript_retry_safe = True
            raise
        revisions, row = prepare(reply, session_id)
        state = SimpleNamespace(sessions={} if row is None else {session_id: row})
        if row is None:
            return on_missing(state) if on_missing is not None else None
        before = {key: cell(value) for key, value in row.items()}
        result = reduce(state)
        ctx.require_writable()
        wire = {key: cell(value) for key, value in row.items()}
        changes = {key: value for key, value in wire.items() if value != before[key]}
        if not changes:
            return result
        try:
            ack = client.call(PATH+'patch', session_id=session_id, epoch=epoch, operation=operation,
                              expected_revisions=revisions, expected_cut=reply['cut'], changes=changes)
            expected = revisions | dict(authority=revisions['authority']+1)
            if type(ack) is not dict or ack.keys() != {'revisions'} or clocks(ack['revisions']) != expected:
                raise bad()
        except AuthorityRefusal as exc:
            if retry_conflict(exc, attempt):
                continue
            if proven_conflict(exc):
                exc.transcript_retry_safe = True
            exc.transcript_plan_result = result
            raise
        except BaseException as exc:
            exc.transcript_plan_result = result
            raise
        return copy.deepcopy(result)
    raise AssertionError('unreachable session patch retry')
