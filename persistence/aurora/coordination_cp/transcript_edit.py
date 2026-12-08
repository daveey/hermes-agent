"""Detached physical transcript/lease transitions; one typed CP commit.

No SQL interpreter or local persistence. Host liveness is sampled before each
pure reducer; only a proven four-clock/cut conflict permits recomputation.
"""
from __future__ import annotations

import base64
import copy
import hashlib
import json
import math
import time
from dataclasses import dataclass

from process_identity import holder_process_is_dead

from ...core.errors import AuthorityRefusal, PermanentStoreError, SessionRowMissing, StoreUnavailable, TransientStoreError
from .._runtime_physical import observation
from .._worker_graph_rows import TABLES, bad, clocks, rows as valid_rows
from .original_cells import scalar
from .transcript import COLUMNS, prepare as prepare_transcript
from .transaction import CONFLICT_ATTEMPTS, CoordinationClient, proven_conflict, retry_conflict

PATH='runtime/transcript/edit/'


def cell(value):
    if value is None:return ['null',None]
    if type(value) is str:return ['text',value]
    if type(value) is int:return ['integer',str(value)]
    if type(value) is float and not math.isnan(value):return ['real',value.hex()]
    if type(value) is bytes:return ['blob',base64.b64encode(value).decode('ascii')]
    raise bad()


def digest(value):
    return hashlib.sha256(json.dumps(value,ensure_ascii=False,sort_keys=True,separators=(',',':'),allow_nan=False).encode()).hexdigest()


@dataclass
class Edit:
    sessions: dict
    messages: list
    sequence: int
    workers: dict
    native_lease: dict | None
    now: float
    dead: frozenset


def prepare(reply):
    if type(reply) is not dict or reply.keys() != {'revisions','source','cut'}:
        raise bad()
    value=reply['source']
    if type(value) is not dict or value.keys() != {'transcript','workers','native_lease'} or digest(value) != reply['cut']:
        raise bad()
    revisions,sessions=prepare_transcript(dict(revisions=reply['revisions'],source=value['transcript'],cut=digest(value['transcript'])))
    workers=value['workers']
    tables=[table for table in TABLES if table.domain=='workers']
    if type(workers) is not dict or workers.keys() != {table.label for table in tables}:
        raise bad()
    for table in tables:valid_rows(workers[table.label],table)
    lease=value['native_lease']
    if lease is not None:
        if (type(lease) is not dict or lease.keys() != {'session_id','conversation_id','holder','acquired_at','expires_at'}
                or any(type(lease[k]) is not str for k in ('session_id','conversation_id','holder'))
                or any(type(lease[k]) not in (int,float) or not math.isfinite(lease[k]) for k in ('acquired_at','expires_at'))):
            raise bad()
    records=[{k:scalar(v) for k,v in row.items()} for row in value['transcript']['messages']]
    holders={r['holder'] for label in ('turn_leases','compression_locks') for r in workers[label]}
    if lease is not None:holders.add(lease['holder'])
    dead=frozenset(holder for holder in holders if holder_process_is_dead(holder))
    return revisions,Edit(sessions,records,value['transcript']['sequence'],copy.deepcopy(workers),copy.deepcopy(lease),time.time(),dead)


def run(ctx, session_id, reduce, *, on_missing=None, operation=None):
    ctx.require_writable()
    if ctx.coordination_owner is None:
        raise PermanentStoreError('Physical transcript edit requires the existing owner')
    client=CoordinationClient(ctx.transport,ctx.coordination_owner)
    for attempt in range(CONFLICT_ATTEMPTS):
        try:
            epoch=observation(ctx)['epoch']
            if epoch is None:raise AuthorityRefusal('stale_epoch')
            reply=client.call(PATH+'read',session_id=session_id,epoch=epoch)
        except (StoreUnavailable, TransientStoreError, TimeoutError) as exc:
            # The caller may repeat this read-only attempt, never an uncertain replace.
            exc.transcript_retry_safe = True
            raise
        except AuthorityRefusal as exc:
            if exc.reason in {'storage_unavailable', 'revision_conflict'}:
                exc.transcript_retry_safe = True
            raise
        revisions,state=prepare(reply)
        if session_id not in state.sessions:
            if on_missing is not None:return on_missing(state)
            raise SessionRowMissing(session_id)
        before_workers=copy.deepcopy(state.workers)
        before=(copy.deepcopy(state.sessions[session_id]),copy.deepcopy(state.messages),state.sequence,
                copy.deepcopy(state.native_lease))
        result=reduce(state)
        ctx.require_writable()
        if (before == (state.sessions[session_id],state.messages,state.sequence,state.native_lease)
                and before_workers == state.workers):
            return result
        body=dict(session={k:cell(v) for k,v in state.sessions[session_id].items()},
            messages=[{k:cell(row[k]) for k in COLUMNS} for row in state.messages if row['session_id']==session_id],
            sequence=state.sequence,workers=state.workers,native_lease=state.native_lease)
        if operation is not None:body['operation']=operation
        try:
            ack=client.call(PATH+'replace',session_id=session_id,epoch=epoch,expected_revisions=revisions,
                            expected_cut=reply['cut'],**body)
            expected=revisions | dict(authority=revisions['authority']+1,
                                      workers=revisions['workers']+int(before_workers!=state.workers))
            if type(ack) is not dict or ack.keys() != {'revisions'} or clocks(ack['revisions']) != expected:
                raise bad()
        except AuthorityRefusal as exc:
            if not retry_conflict(exc, attempt):
                if proven_conflict(exc):
                    exc.transcript_retry_safe = True
                exc.transcript_plan_result=result
                raise
            continue
        except BaseException as exc:
            # A failed/unknown publication may expose prepared identities to
            # batch progress, never as acknowledged row ids or snapshots.
            exc.transcript_plan_result=result
            raise
        return result
    raise AssertionError('unreachable transcript edit retry')
