"""A local receipt's compression catch-up (#140060), committed off the owner loop.

``adopt_untracked_compression`` takes the writer lock, up to ``_WRITE_PATIENCE_S`` when contended. On
the owner loop that stalls every profile it serves (streams, controls, admissions), including during
a hot-profile activation. So the async paths that restore a receipt (boot and hot-profile recovery, a
socket's first read) commit the catch-up in a worker first, and the restore that follows only reads.
A restore reached synchronously on the loop hands it to a tracked worker (``schedule_adoption``).
"""
import asyncio
from concurrent.futures import ThreadPoolExecutor
from contextvars import copy_context
import logging
from functools import partial

from persistence.core.errors import AuthorityRefusal, PermanentStoreError

logger = logging.getLogger(__name__)


def on_owner_loop():
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return False
    return True


def _binding(receipt):
    """The stored receipt *receipt* as the ``SessionBinding`` the bindings verbs compare."""
    from persistence.authority.bindings import SessionBinding
    return SessionBinding(
        profile_id=receipt['profile_id'], principal_id=receipt['principal_id'], request_id=receipt['request_id'],
        session_id=receipt['session_id'], route=receipt['route'], entry=receipt['entry'], policy=receipt['policy'],
        lineage=tuple(receipt.get('lineage', [receipt['session_id']])), legacy_session_id=receipt.get('legacy_session_id'))


def _due(authority, sid):
    """*sid*'s stored receipt when a catch-up would commit for it on this owner, else None. Read-only."""
    from gateway.session_local_recovery import _relational_preparation, owned_receipt
    from gateway.session_persistence import authority_persistence
    try:
        bindings = authority_persistence(authority).bindings
        if callable(getattr(type(bindings), 'relational_compression_due', None)):
            from persistence.authority.receipt_codec import receipt_of
            due = bindings.relational_compression_due(sid, epoch=authority.epoch)
            if due is not None:
                return receipt_of(due)
        if _relational_preparation(authority, sid) is not None:
            return None
    except AuthorityRefusal:
        raise
    except (KeyError, TypeError, ValueError, AttributeError, PermanentStoreError):
        return None  # normal restore logs/refuses malformed receipt data
    try:
        receipt = owned_receipt(authority, sid)[0]
        return receipt if authority_persistence(authority).bindings.compression_adoptable(_binding(receipt)) else None
    except (KeyError, TypeError, ValueError, AttributeError):
        return None  # the restore refuses this receipt and logs the check that failed


def _adopt(authority, sid, receipt):
    from gateway.session_persistence import authority_persistence
    authority_persistence(authority).bindings.adopt_untracked_compression(
        epoch=authority.epoch, session_id=sid, expected=_binding(receipt))


async def adopt_before_restore(authority, sid, *, tracked=True):
    """Commit *sid*'s due catch-up in a worker, so the restore that follows only reads.

    ``tracked=False``: an authority still being built, not yet published for retirement to join.

    A refused due check (no relational receipt, unknown execution) commits nothing and returns
    False: the restore that follows judges the receipt itself and answers with a typed refusal.
    Raising here instead crashed the first ``session.*`` RPC on any un-restored session (archive,
    rename) with an untyped ``request_failed``."""
    try:
        receipt = await asyncio.to_thread(_due, authority, sid)
    except AuthorityRefusal as exc:
        logger.info('Local session %s: compression prepass refused (%s); restore judges it', sid, exc.reason)
        return False
    return await _commit_due(authority, sid, receipt, tracked=tracked)


async def _commit_due(authority, sid, receipt, *, tracked):
    if receipt is None:
        return True
    write = partial(_adopt, authority, sid, receipt)
    try:
        if tracked:
            from gateway.session_runtime_workers import tracked_write
            await tracked_write(authority, write)
        else:
            await asyncio.to_thread(write)
    except AuthorityRefusal as exc:  # the restore that follows refuses the receipt and logs it
        logger.warning('Local session %s compression catch-up failed: %s', sid, exc.reason)
        return False
    return True


def _due_receipts(authority):
    from gateway.session_local_recovery import local_receipt_ids

    ids = list(local_receipt_ids(authority))
    # Preparation is shielded/joined by session_local_startup before an unpublished
    # authority can unwind or a published authority can retire. No writes in this pool.
    with ThreadPoolExecutor(max_workers=8, thread_name_prefix='local-adoption') as pool:
        futures = [pool.submit(copy_context().run, _due, authority, sid) for sid in ids]
        receipts = []
        for sid, future in zip(ids, futures):
            try:
                receipt = future.result()
            except AuthorityRefusal as exc:
                if exc.reason != 'unknown_execution':
                    raise
                # Keep boot available for supported recovery controls; the restore
                # still judges this receipt and refuses unknown execution.
                logger.info('Local session %s: startup compression prepass refused (%s); restore judges it',
                            sid, exc.reason)
                continue
            receipts.append((sid, receipt))
        return receipts


async def adopt_local_compressions(authority, *, tracked=False):
    """Boot: parallel read-only due checks, then the unchanged ordered CAS writes."""
    for sid, receipt in await asyncio.to_thread(_due_receipts, authority):
        await _commit_due(authority, sid, receipt, tracked=tracked)


def schedule_adoption(authority, sid, receipt):
    """A sync restore on the owner loop found *receipt*'s catch-up due: commit it in a tracked worker,
    then publish the session on the loop. One worker per session at a time."""
    from gateway.session_runtime_workers import track_mutation
    pending = getattr(authority, '_local_adoptions', None)
    if pending is None:
        pending = authority._local_adoptions = {}
    if sid in pending and not pending[sid].done():
        return
    logger.info('Local session %s: committing its compression catch-up off the owner loop', sid)

    async def adopt_then_publish():
        try:
            await asyncio.to_thread(_adopt, authority, sid, receipt)
            if not getattr(authority, 'retiring', False):
                from gateway.session_local_recovery import restore_local_session
                restore_local_session(authority, sid)
        except AuthorityRefusal as exc:
            logger.warning('Local session %s paused after its compression catch-up: %s', sid, exc.reason)
    pending[sid] = track_mutation(authority, adopt_then_publish())
