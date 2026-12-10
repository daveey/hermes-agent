"""Relational local-receipt fences in the ordinary admission transaction.

The session row is already locked by the caller. Receipt writers use that same
row lock; no graph clocks, retained-source journal or alternate FIFO is involved.
Continuation callers explicitly address the physical target and its single FIFO.
"""
from __future__ import annotations

import json
from typing import NoReturn

from fastapi import HTTPException

from .typed_legacy_runtime import eligible


def refuse(reason) -> NoReturn:
    raise HTTPException(409, detail={'reason': reason})


async def idle_lease(conn, session_id):
    from .routes.coordination_transcript_edit import lock_turn_lease_conversation
    from .routes.turn_leases import conversation_key

    key = await conversation_key(conn, session_id)
    if key is None:
        refuse('not_found')
    lease = await lock_turn_lease_conversation(conn, key, timeout='1s')
    if lease is not None and await conn.fetchval(
            'SELECT $1::timestamptz > clock_timestamp()', lease['expires_at']):
        refuse('active_turn_lease')


async def lock_runtime_writers(conn, owner):
    if owner is None:
        return
    # Reuse the existing worker writer lock order, without graph snapshots,
    # readiness changes, revision updates or absent-scope provisioning.
    for table in ('aurora_coordination_scopes', 'aurora_authority_scopes',
                  'aurora_delegation_scopes', 'aurora_worker_coordination_scopes'):
        await conn.fetchval(f'SELECT revision FROM {table} WHERE install_id=$1 AND profile_home=$2 FOR UPDATE',
                            owner.install_id, owner.profile_home)


async def check(conn, owner, session, expected, *, claiming=False):
    """Recheck exact configuration after the ordinary session lock, before writes.

    Unselected old callers retain their old wire contract. Publishing a new
    relational receipt selects this mode; omission is not a way around its guard.
    A stale caller that supplied bytes still refuses after deletion.
    """
    if owner is None:
        if expected is not None:
            refuse('owner_mismatch')
        return
    root = session['id']
    if expected is not None:
        try:
            value = json.loads(expected)
            root = value['session_id']
            if not isinstance(root, str):
                refuse('revision_conflict')
        except (ValueError, TypeError, KeyError, RecursionError):
            refuse('revision_conflict')
    row = await conn.fetchrow(
        'SELECT r.receipt,r.target_session_id,r.adopted_lineage FROM session_binding_receipts r '
        'JOIN sessions s ON s.id=r.session_id '
        'WHERE r.install_id=$1 AND r.profile_home=$2 AND r.session_id=$3 '
        'AND s.coordination_install_id=$1 AND s.coordination_profile_home=$2',
        owner.install_id, owner.profile_home, root)
    if row is None and expected is None:
        selected = await conn.fetchval(
            'SELECT 1 FROM session_binding_receipts WHERE install_id=$1 AND profile_home=$2 '
            'AND target_session_id=$3 LIMIT 1', owner.install_id, owner.profile_home, session['id'])
        if selected is not None:
            refuse('revision_conflict')
        return
    if row is None or expected is None or row['receipt'] != expected:
        refuse('revision_conflict')
    # Admission's existing lock helper returns only its counter projection.
    # Read eligibility from the locked physical row, not that partial envelope.
    session = await conn.fetchrow('SELECT * FROM sessions WHERE id=$1', session['id'])
    if session is None:
        refuse('not_found')
    value = json.loads(row['receipt'])
    lineage = value.get('lineage', [root])
    if (row['target_session_id'] != session['id'] or lineage[-1] != session['id']
            or len(lineage) > 100 or len(set(lineage)) != len(lineage)
            or len(lineage) > 1 and row['adopted_lineage'] != lineage
            or session['original_compression_cells'] is None and not eligible(session, owner)):
        refuse('storage_unavailable')
    # This is not an alias queue: every enqueue/claim uses target_session_id as
    # the URL, durable admission.session_id, generation and settlement identity.
    # Reconciliation alone cannot authorize a forged continuation lineage.
    # Re-resolve current topology under the same owner writer lock. A stored
    # grant cannot keep an ended target or newly ambiguous continuation alive.
    if len(lineage) > 1:
        from .routes.relational_adoption import chain

        nodes = await chain(conn, owner, root)
        if [node['id'] for node in nodes] != lineage or nodes[-1]['ended_at'] is not None:
            refuse('storage_unavailable')
    if claiming:
        await mutable(conn, owner, set(lineage))


async def patch_generation(conn, body, fence, session):
    """Keep the legacy unselected PATCH counter path without growing runtime.py."""
    from . import original_admission_counters as counters

    generation = int(session['runtime_generation']) + 1
    await counters.publish(conn, body.physical_owner, fence, session, 'runtime_generation', generation)
    return generation, int(session['runtime_revision'])


async def mutable(conn, owner, session_ids):
    """Receipt edits/deletion cannot revoke configuration under a live execution.

    Queued work is allowed: a claim must validate a fresh exact receipt witness.
    Unknown work is never reset or replayed by configuration reconciliation.
    """
    ids = sorted(session_ids)
    statuses = await conn.fetch(
        "SELECT status FROM runtime_admissions WHERE session_id=ANY($1::text[]) "
        "AND status IN ('started','unknown') UNION ALL "
        "SELECT status FROM worker_executions WHERE session_id=ANY($1::text[]) "
        "AND status IN ('registered','running','unknown')", ids)
    statuses += await conn.fetch(
        "SELECT status FROM aurora_coord_worker_executions WHERE install_id=$1 AND profile_home=$2 "
        "AND session_id=ANY($3::text[]) AND status IN ('registered','running','unknown')",
        owner.install_id, owner.profile_home, ids)
    if any(row['status'] == 'unknown' for row in statuses):
        refuse('unknown_execution')
    if statuses:
        refuse('session_busy')
    for sid in ids:
        await idle_lease(conn, sid)
    lease = await conn.fetchval(
        'SELECT 1 FROM aurora_coord_turn_leases WHERE install_id=$1 AND profile_home=$2 '
        'AND conversation_id=ANY($3::text[]) AND expires_at>extract(epoch FROM clock_timestamp()) LIMIT 1',
        owner.install_id, owner.profile_home, ids)
    if lease is not None:
        refuse('active_turn_lease')
