"""Typed compression adoption. The receipt's entry is the typed routing record.

Execution always uses the physical target URL and its existing FIFO. This API
never moves queued inputs, rewrites logical IDs, or creates an alias queue.
"""
from __future__ import annotations

import hashlib
import json

from fastapi import APIRouter, Request
from pydantic import Field

from .. import original_admission_counters as counters
from ..lineage_policy import lineage_edge_sql
from ..relational_receipt_runtime import lock_runtime_writers, mutable, refuse
from .coordination_runtime import check_epoch
from .relational_state import (
    Hash,
    Key,
    Owner,
    Reconcile,
    StateRoute,
    owned_session,
    transaction,
)

router = APIRouter(prefix='/v1/state', tags=['state'], route_class=StateRoute)
MAX = 2**63 - 1


class AdoptionRead(Owner):
    epoch: int = Field(strict=True, ge=1, le=MAX)


class AdoptionReplace(AdoptionRead, Reconcile):
    expected_cut: Hash


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=False,
        separators=(',', ':'), allow_nan=False).encode('utf-8')).hexdigest()


def continuation(row):
    meta = row['metadata']
    config = meta.get('model_config', {})
    if isinstance(config, str):
        try:
            config = json.loads(config)
        except (ValueError, RecursionError):
            return False
    flags = ('_branched_from', '_reset_from', '_delegate_from')
    return (isinstance(config, dict) and not any(k in meta or k in config for k in flags)
            and row['source'] != 'tool')


async def chain(conn, owner, root):
    """Bounded typed source, stabilized by the existing owner DML lock.

    Only session projections are returned, never retained SQLite cells. Children
    are read before owner filtering: a foreign continuation is a refusal, not an
    invisible candidate. Multiple continuations are ambiguous, never guessed.
    """
    rows = []
    sid = root
    while True:
        if len(rows) == 100 or sid in {r['id'] for r in rows}:
            refuse('storage_unavailable')
        await owned_session(conn, owner, sid)
        row = await conn.fetchval('''SELECT to_jsonb(s)-'original_compression_cells'
            FROM sessions s WHERE id=$1''', sid)
        rows.append(row)
        if row['metadata'].get('end_reason') != 'compression' or row['ended_at'] is None:
            break
        children = await conn.fetch(f'''SELECT c.id,c.source,c.metadata FROM sessions c
            JOIN sessions p ON p.id=$1 WHERE {lineage_edge_sql('c', 'p')}
            ORDER BY c.id COLLATE "C" LIMIT 102''', sid)
        if len(children) > 100:
            refuse('storage_unavailable')
        candidates = [r['id'] for r in children if continuation(r)]
        if len(candidates) != 1:
            refuse('storage_unavailable')
        sid = candidates[0]
    if len(json.dumps(rows, ensure_ascii=False).encode('utf-8')) > 65536:
        refuse('storage_unavailable')
    return rows


async def cut(conn, body, root):
    stored = await conn.fetchrow('''SELECT receipt,adopted_lineage FROM session_binding_receipts
        WHERE install_id=$1 AND profile_home=$2 AND session_id=$3''',
        body.install_id, body.profile_home, root)
    if stored is None:
        refuse('revision_conflict')
    rows = await chain(conn, body, root)
    return {'receipt': stored['receipt'], 'adopted_lineage': stored['adopted_lineage'], 'sessions': rows}


async def lock(conn, body):
    await lock_runtime_writers(conn, body)
    # Existing writer primitive, also used by ordinary runtime counter publication.
    # Acquired before session tuples, never a new process-exclusion prerequisite.
    fence = await counters.begin(conn, body)
    await check_epoch(conn, body, body.epoch)
    return fence


@router.post('/session-receipts/{session_id}/adoption/read')
async def read_adoption(request: Request, session_id: Key, body: AdoptionRead):
    async with transaction(request.app.state.db) as conn:
        await lock(conn, body)
        value = await cut(conn, body, session_id)
    return {'source': value, 'cut': digest(value)}


@router.post('/session-receipts/{session_id}/adoption')
async def adopt(request: Request, session_id: Key, body: AdoptionReplace):
    async with transaction(request.app.state.db) as conn:
        fence = await lock(conn, body)
        source = await cut(conn, body, session_id)
        if digest(source) != body.expected_cut or source['receipt'] != body.expected_receipt:
            refuse('revision_conflict')
        saved = json.loads(source['receipt'])
        proposed = json.loads(body.receipt)
        prior = saved.get('lineage', [session_id])
        lineage = [r['id'] for r in source['sessions']]
        if (saved['session_id'] != session_id or saved['profile_id'] != body.profile_home
                or len(lineage) < 2 or len(lineage) < len(prior) or lineage[:len(prior)] != prior
                or len(lineage) == len(prior) and source['adopted_lineage'] == lineage
                or digest(proposed) != digest(dict(saved, lineage=lineage,
                    entry=dict(saved['entry'], session_id=lineage[-1])))):
            refuse('invalid_params')
        if source['sessions'][-1]['ended_at'] is not None:
            refuse('storage_unavailable')
        ids = set(lineage)
        await mutable(conn, body, ids)
        # No queue is silently stranded by changing the current physical target.
        # Existing work must settle/cancel before adoption; no reset or replay.
        if await conn.fetchval("SELECT 1 FROM runtime_admissions WHERE session_id=ANY($1::text[]) "
                "AND status='queued' LIMIT 1", sorted(ids)):
            refuse('session_busy')
        row = await conn.fetchrow('SELECT * FROM sessions WHERE id=$1', session_id)
        revision = row['runtime_revision']
        if revision >= MAX:
            refuse('revision_exhausted')
        await conn.execute('''UPDATE session_binding_receipts SET receipt=$4,target_session_id=$5,adopted_lineage=$6
            WHERE install_id=$1 AND profile_home=$2 AND session_id=$3''',
            body.install_id, body.profile_home, session_id, body.receipt, lineage[-1], lineage)
        await counters.publish(conn, body, fence, row, 'runtime_revision', revision+1)
    return {'receipt': body.receipt, 'target_session_id': lineage[-1], 'runtime_revision': revision+1}
