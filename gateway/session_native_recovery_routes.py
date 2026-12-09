"""Rebuild queued native routes from currently verified connector provenance."""
import asyncio
from concurrent.futures import ThreadPoolExecutor
from contextvars import copy_context
import logging
from typing import Any

from gateway.session_envelope import restore_native_source
from gateway.session_persistence import authority_persistence
from persistence.core.errors import AuthorityRefusal

logger = logging.getLogger(__name__)

# Background retries of a late connection's durable recovery (seconds before each attempt).
_RECOVERY_RETRY_DELAYS = (5, 30, 120, 300)


def bounded_native_reads(read, items):
    """Ordered, profile-bound reads; join every reader before releasing its store."""
    with ThreadPoolExecutor(max_workers=8, thread_name_prefix='native-recovery') as pool:
        futures = [pool.submit(copy_context().run, read, item) for item in items]
        return [future.result() for future in futures]


def native_route_owners(runner, authority, entries):
    """One membership/lineage observation for this home's route snapshot, if supported.

    Resolve homes first: a shared routing index must never probe another home's IDs.
    Selected routing keeps its existing per-session store and identity semantics.
    The result is preparation only; native sender/route authorization still follows.
    """
    from gateway.run_restored_delivery import routed_session_authority
    from gateway.session_store_binding import selected_routing
    if selected_routing(authority) is not None:
        return None
    store = authority_persistence(authority)
    read = getattr(getattr(store, 'lineage', None), 'owned_lineages', None)
    if not callable(read):
        return None  # older repository adapters retain the bounded scalar path
    routed = [(entry.session_key, entry.session_id) for entry in entries
              if routed_session_authority(runner, entry.origin, expected=authority) is not None]
    lineages = read([sid for _, sid in routed])
    return {(key, sid): lineage[0] if lineage else sid
            for key, sid in routed if (lineage := lineages.get(sid)) is not None}


async def joined_native_read(authority, read, *args):
    """Cancellation cannot retire a store while its blocking preparation still uses it."""
    from gateway.session_runtime_workers import track_mutation

    task = track_mutation(authority, asyncio.to_thread(read, *args))
    completion = asyncio.gather(task, return_exceptions=True)
    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError:
        while not completion.done():
            try:
                await asyncio.shield(completion)
            except asyncio.CancelledError:
                continue
        raise


def native_recovery_targets(authority, ids):
    """Share forward-tip metadata for validation; selected stores keep scalar addressing."""
    from gateway.session_store_binding import selected_routing
    if selected_routing(authority) is not None:
        return None
    store = authority_persistence(authority)
    read = getattr(getattr(store, 'lineage', None), 'tips', None)
    if not callable(read):
        return None
    try:
        return read(ids)
    except AuthorityRefusal as exc:
        return dict.fromkeys(ids, exc)  # retain the per-session validation refusal outcome


def _latest_native(authority: Any, owner: str) -> Any:
    """The session's newest native admission payload, or None (one newest-first read, not its history)."""
    row = authority_persistence(authority).admissions.latest_admission(session_id=owner,
                                                                       payload_marker='native_text_v1')
    return row.payload if row is not None else None


def recovered_native_source(runner: Any, authority: Any, entry: Any, owner: str) -> Any:
    """Old routing entries may lack a receiving bot; a verified admission names it.

    Never infer a primary transport from an unverified stored profile. The regular
    recovery preflight still checks every queued sender before scheduling any work.
    """
    payload = _latest_native(authority, owner)
    if payload is not None:
        try:
            return restore_native_source(payload, runner)
        except AuthorityRefusal:
            pass  # the authority reports the precise refusal without consuming the queue
    return runner._restored_source(entry)


def verified_restored_relay_source(runner: Any, entry: Any) -> Any:
    """Verify a settled Relay lane too, without trusting an old primary-bot guess."""
    from gateway.run_restored_delivery import restored_session_authority

    authority = restored_session_authority(runner, entry, entry.origin)
    if authority is None:
        return None
    payload = _latest_native(authority, authority.logical_owner(entry.session_id))
    if payload is None:
        return None
    envelope = payload['native_text_v1']
    if envelope.get('route') != entry.session_key or 'relay' not in envelope.get('provenance', {}):
        return None
    try:
        return restore_native_source(payload, runner)
    except AuthorityRefusal:
        return None  # no current verified connector: keep the ordinary fail-closed selector


async def recover_after_late_connection(runner: Any) -> None:
    """A late Relay connection retries every served profile's durable FIFO. A failure here is a
    recovery failure, not a connection failure: it is logged and retried in the background, never
    raised into the reconnect watcher, which would dispose the adapter it has just published."""
    from gateway.session_authorities import serving_authorities

    for authority in serving_authorities(runner):
        if not await _try_recover(runner, authority):
            runner._retain_background_task(asyncio.create_task(_retry_recovery(runner, authority)))


async def _try_recover(runner: Any, authority: Any) -> bool:
    from gateway.run_runtime import recover_profile_native_sessions

    try:
        await recover_profile_native_sessions(runner, authority)
        return True
    except Exception:
        logger.warning("Native recovery after a late Relay connection failed (%s)",
                       getattr(authority, 'profile_id', '?'), exc_info=True)
        return False


async def _retry_recovery(runner: Any, authority: Any) -> None:
    for delay in _RECOVERY_RETRY_DELAYS:
        await asyncio.sleep(delay)
        if not getattr(runner, '_running', True) or await _try_recover(runner, authority):
            return
    logger.error("Native recovery for %s gave up; queued input runs at the next restart or reconnect",
                 getattr(authority, 'profile_id', '?'))
