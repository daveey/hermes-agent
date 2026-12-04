"""A live interactive owner continues once after a proven connection outage.

Never replay the failed admission or its tools. Retain the returned result until the
store is healthy, settle it interrupted, then admit a fresh restart-style continuation
through the same FIFO. Its request identity is the failed admission, not a retry clock.
"""
import asyncio
import logging
import time
from datetime import datetime

from gateway.config import Platform
from gateway.session_operator import is_viewer_input
from gateway.session_persistence import authority_persistence
from persistence.core.errors import STORE_FAILURES, AuthorityRefusal

logger = logging.getLogger(__name__)


def _publish(live, ref, pending):
    live.resume_pending = pending
    with live.event_stream.lock:
        live.event_stream.publish(ref.session_id, {
            'resume_pending': pending, 'resume_reason': 'persistence_unreachable' if pending else None,
        }, event_type='session.info')


def _entry(authority, live):
    # The running turn already loaded this route. Do not issue a read to the dead backend.
    store = authority.runner.session_store
    with store._lock:
        return store._entries.get(live.route)


def _owner_exiting(authority, live, ref):
    return (authority.runner._draining or authority.retiring
            or authority.sessions.get(ref.session_id) is not live)


def _cancelled(authority, live, ref, row):
    return (not live.resume_pending
            or authority.pending_stops.get(ref.session_id) == row['generation']
            or authority.delivered_stops.get(ref.session_id) == row['generation'])


def _stopped(authority, live, ref, row):
    return _owner_exiting(authority, live, ref) or _cancelled(authority, live, ref, row)


async def prepare_resume(authority, live, ref, row):
    """Keep the captured result known while storage is down, rather than fencing it unknown.

    Only a person's interactive local turn gets this allowance. Automation (including
    this recovery's own admission), finite CLI jobs and managed workers keep their own
    failure/retry policy. Disk, corruption, locks and unclassified errors never enter.
    """
    captured = authority.pending_results.get(row['admission_id']) or {}
    result = captured.get('result') or {}
    if (result.get('failure_reason') != 'session_persistence_failed:unreachable'
            or live.source.platform != Platform.LOCAL or not is_viewer_input(row)
            or row['payload'].get('finite') or 'kanban_card_v1' in row['payload']):
        return False
    entry = _entry(authority, live)
    if entry is None or entry.suspended:
        return False
    entry.resume_pending = True
    reason = 'persistence_unreachable:' + row['admission_id']
    entry.resume_reason = reason
    entry.last_resume_marked_at = datetime.now()
    result.update(interrupted=True, completed=False, resume_pending=True)
    _publish(live, ref, True)
    from gateway.run import _auto_continue_freshness_window
    deadline = time.monotonic() + _auto_continue_freshness_window()
    health = authority_persistence(authority).health
    while time.monotonic() < deadline and not _stopped(authority, live, ref, row):
        probe = await asyncio.to_thread(health.probe, fresh=True)
        if probe.status == 'ok':
            # Persist the marker only after readiness. During the outage its live carrier
            # is the authoritative owner, not a local shadow transcript or a failed write.
            try:
                async with live.mutation_lock:
                    if _entry(authority, live) is not entry or entry.resume_reason != reason or entry.suspended:
                        break
                    await authority.runner.async_session_store.mark_resume_pending(live.route, reason=reason)
                    return True
            except (OSError, *STORE_FAILURES):
                logger.debug('Recovery marker waits for persistence', exc_info=True)
        await asyncio.sleep(5)
    result.pop('resume_pending', None)
    await _clear_marker(authority, live, ref, row)
    return False


async def _clear_marker(authority, live, ref, row, *, retry=False):
    from gateway.run import _auto_continue_freshness_window
    deadline = time.monotonic() + _auto_continue_freshness_window()
    while True:
        if retry:
            await asyncio.sleep(5)
            if (authority.retiring or authority.runner._draining
                    or authority.sessions.get(ref.session_id) is not live):
                return
        async with live.mutation_lock:
            entry = _entry(authority, live)
            if entry is not None and entry.resume_pending and entry.resume_reason != (
                    'persistence_unreachable:' + row['admission_id']):
                return  # another failure/reset owns the route now
            # The allowance is consumed, even if durable cleanup temporarily fails.
            # Do not keep painting an admitted/completed continuation interrupted.
            _publish(live, ref, False)
            try:
                await authority.runner.async_session_store.clear_resume_pending(live.route)
                return
            except (OSError, *STORE_FAILURES):
                logger.debug('Recovery marker clear deferred by persistence', exc_info=True)
        if time.monotonic() >= deadline or authority.retiring:
            return
        if not retry:
            # Cleanup must not hold the FIFO that is about to run the admitted wake.
            from gateway.session_runtime_workers import track_mutation
            track_mutation(authority, _clear_marker(authority, live, ref, row, retry=True))
            return


def schedule_restored_resume(authority, live, ref):
    entry = _entry(authority, live)
    if entry is not None and entry.resume_pending and str(entry.resume_reason or '').startswith(
            'persistence_unreachable:'):
        from gateway.session_runtime_workers import track_mutation
        track_mutation(authority, restore_resume(authority, ref))


async def restore_resume(authority, ref):
    # Startup publication and direct recovery callers may overlap. Acquire custody
    # before any await, not merely at the eventual deterministic admission.
    live = authority.sessions[ref.session_id]
    entry = _entry(authority, live)
    key = (ref.session_id, id(live), str(entry.resume_reason if entry else ''))
    flights = getattr(authority, '_persistence_restore_flights', None)
    if flights is None:
        flights = authority._persistence_restore_flights = set()
    if key in flights:
        return
    flights.add(key)
    try:
        await _restore_resume(authority, live, ref)
    finally:
        flights.discard(key)


async def _restore_resume(authority, live, ref):
    """Recover a marker after settlement committed but before continuation admission ACKed.

    A started/unknown original still requires explicit resolution. A previously admitted
    continuation deduplicates by the original failure id, even across owner restarts.
    """
    from gateway.run import _is_fresh_gateway_interruption
    from gateway.session_authority import admission_row
    entry = _entry(authority, live)
    if entry is None or not entry.resume_pending:
        return
    reason = str(entry.resume_reason or '')
    if not reason.startswith('persistence_unreachable:') or not _is_fresh_gateway_interruption(
            entry.last_resume_marked_at):
        return
    # Publish before the first remote read: an idle fresh owner must latch Stop
    # while validating the durable marker, not re-arm it after the read returns.
    _publish(live, ref, True)
    failed_id = reason.partition(':')[2]
    from gateway.run import _auto_continue_freshness_window
    deadline = time.monotonic() + _auto_continue_freshness_window()
    try:
        while (live.resume_pending and not authority.retiring and not authority.runner._draining
               and authority.sessions.get(ref.session_id) is live
               and _entry(authority, live) is entry and entry.resume_reason == reason
               and time.monotonic() < deadline):
            try:
                saved = await _restored_row(authority, ref, failed_id)
                if saved is not None:
                    await enqueue_resume(authority, live, ref, admission_row(saved))
                return
            except (OSError, *STORE_FAILURES):
                logger.debug('Restored recovery waits for persistence', exc_info=True)
            await asyncio.sleep(5)
    finally:
        # Failed reads must neither strand a live pending signal nor re-arm Stop.
        # Invalid/unknown originals retain durable custody for explicit resolution.
        cancelled = not live.resume_pending
        if _entry(authority, live) is entry and entry.resume_reason == reason:
            _publish(live, ref, False)
        if cancelled and authority.pending_stops.get(ref.session_id) is not None:
            await _clear_marker(authority, live, ref, {'admission_id': failed_id})


async def _restored_row(authority, ref, failed_id):
    store = authority_persistence(authority)
    saved = await asyncio.to_thread(store.admissions.get, admission_id=failed_id)
    if (saved is None or saved.target_session_id != ref.session_id
            or saved.status != 'terminal' or saved.outcome != 'interrupted'):
        return None
    result = await asyncio.to_thread(store.admissions.settled_result, admission_id=failed_id)
    value = ((result.result or {}).get('result') or {}) if result is not None else {}
    if (value.get('failure_reason') != 'session_persistence_failed:unreachable'
            or value.get('resume_pending') is not True):
        return None
    return saved


async def _handoff_existing(authority, live, ref, row, existing):
    if existing.status != 'queued':
        return
    if _cancelled(authority, live, ref, row):
        await authority._refuse_head(ref, existing.admission_id, 'interrupted')
    elif not _owner_exiting(authority, live, ref):
        authority._schedule(ref)


async def _enqueue_attempt(authority, live, ref, row, identity, text):
    from gateway.session_automation import admit_route_wake
    store = authority_persistence(authority)
    async with live.mutation_lock:
        rows = await asyncio.to_thread(store.admissions.list, session_id=ref.session_id, pending_only=False)
        if _owner_exiting(authority, live, ref):
            return None  # handoff is not consumption; the successor owns the marker
        entry = _entry(authority, live)
        existing = next((item for item in rows if item.request_id == identity
                         and item.principal_id == 'automation:' + live.route), None)
        if existing is not None:
            # Admission may have committed while its ACK was lost. Repair the scheduler
            # handoff, not the write, including on restored startup with no active drain.
            await _handoff_existing(authority, live, ref, row, existing)
            return True
        if (_stopped(authority, live, ref, row)
                or entry is None or entry.suspended or not entry.resume_pending
                or entry.resume_reason != 'persistence_unreachable:' + row['admission_id'] or any(
                    item.status in ('queued', 'unknown') or (
                        item.seq > row['seq'] and is_viewer_input({
                            'request_id': item.request_id, 'payload': item.payload})) for item in rows)):
            return True
        adapter = authority.runner._adapter_for_source(live.source)
        if adapter is None or not await admit_route_wake(
                authority.runner, adapter, live.source, text, 'persistence-resume',
                {'completion_resumes_parent': True}, request_id=row['admission_id']):
            return False
        # Stop can arrive while the remote admission commits. The drain cannot claim
        # under mutation_lock until this cancellation settles.
        if _stopped(authority, live, ref, row):
            admitted = await asyncio.to_thread(store.admissions.list, session_id=ref.session_id, pending_only=False)
            for item in admitted:
                if item.request_id == identity and item.principal_id == 'automation:' + live.route:
                    await _handoff_existing(authority, live, ref, row, item)
        return True


async def enqueue_resume(authority, live, ref, row):
    """Commit one deduplicated continuation after the interrupted result committed.

    A newer human input, Stop, closed/reset route or retired owner wins. Admission
    retries are reads/writes of the same identity; they are not new model attempts.
    """
    from gateway.run import build_resume_recovery_note, _auto_continue_freshness_window
    from gateway.session_automation import route_wake_identity
    deadline = time.monotonic() + _auto_continue_freshness_window()
    text = build_resume_recovery_note('restart_interrupted', '')
    identity = route_wake_identity(authority.runner, live.source, 'persistence-resume', row['admission_id'])
    consumed = False
    try:
        while time.monotonic() < deadline:
            if _owner_exiting(authority, live, ref):
                return
            try:
                outcome = await _enqueue_attempt(authority, live, ref, row, identity, text)
                if outcome is None:
                    return
                if outcome:
                    consumed = True
                    return
            except (OSError, *STORE_FAILURES):
                logger.debug('Recovery admission waits for persistence', exc_info=True)
            except AuthorityRefusal:
                return  # a fence/refusal is never permission to try another identity
            await asyncio.sleep(5)
    finally:
        # A later human turn or Stop also consumes this failure's allowance. Never
        # leave a durable marker that can resurrect superseded work at startup.
        # Retirement/drain without a committed continuation transfers custody;
        # it is not a user cancellation and must survive for the next owner.
        if consumed or _cancelled(authority, live, ref, row) or not _owner_exiting(authority, live, ref):
            await _clear_marker(authority, live, ref, row)
