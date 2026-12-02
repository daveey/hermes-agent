"""Fence an unsettled claim in a live owner without inventing a terminal result."""
import asyncio
import logging
import sqlite3

from gateway.session_producer_lifecycle import drop_producer_turn
from hermes_cli.aurora_sessions import AuroraSessionsError
from hermes_state_errors import is_transient_aurora_error
from hermes_state_runtime import RuntimeStoreError, _admission, _epoch, get_session_admission, settle_steer_transfers

logger = logging.getLogger(__name__)

_TRANSIENT_STORAGE_ERRORS = (OSError, sqlite3.Error, AuroraSessionsError)


def _is_transient_storage_error(exc: BaseException) -> bool:
    """True for retryable SQLite/OS errors and transient Aurora CP disconnects/5xx (never 4xx/guards)."""
    return isinstance(exc, (OSError, sqlite3.Error)) or is_transient_aurora_error(exc)


async def _retry_storage_read(fn, *args, label: str, **kwargs):
    """Run a blocking storage read off-loop, with bounded retries on transient Aurora disconnects."""
    for delay in (*_SETTLE_RETRY_DELAYS_S, None):
        try:
            return await asyncio.to_thread(fn, *args, **kwargs)
        except AuroraSessionsError as exc:
            if not is_transient_aurora_error(exc) or delay is None:
                raise
            logger.warning('%s deferred by storage (%r); retrying in %.1fs', label, exc, delay)
            await asyncio.sleep(delay)


def _settle_aurora_unknown_transfers(authority, row, transfers, *, profile_name: str) -> None:
    """Reconcile steer transfers after marking an Aurora admission ``unknown``.

    Older ``hermes-control-plane`` builds apply ``transfers`` only when ``status == 'terminal'``.
    Undelivered steers are reverted back to ``queued`` (idempotently via ``revert_steer_admission``),
    and delivered steers are marked ``interrupted`` so no user message is stranded in ``steering``.
    """
    if not transfers:
        return
    from hermes_cli.aurora_sessions import AuroraRuntimeRefusal, patch_admission, revert_steer_admission
    for steer_id, delivered in transfers.items():
        if not delivered:
            revert_steer_admission(
                steer_id,
                epoch=authority.epoch,
                profile_name=profile_name,
                expected_generation=row['generation'],
            )
        else:
            try:
                patch_admission(
                    steer_id,
                    epoch=authority.epoch,
                    profile_name=profile_name,
                    status='terminal',
                    outcome='interrupted',
                    expected_status='terminal',
                    expected_generation=row['generation'],
                    expected_owner_epoch=authority.epoch,
                )
            except AuroraRuntimeRefusal as exc:
                if exc.reason not in {'stale_generation', 'not_found'}:
                    raise RuntimeStoreError(exc.reason, detail=exc.detail) from exc


def _mark_unknown(authority, row):
    transfers = _transfers(authority, authority.sessions.get(row['target_session_id']), row)
    if getattr(authority.db, '_aurora_primary', False):
        from hermes_cli.aurora_sessions import AuroraRuntimeRefusal, get_admission, patch_admission
        profile_name = authority.db._aurora_profile_name()
        try:
            adm = patch_admission(
                row['admission_id'],
                epoch=authority.epoch,
                profile_name=profile_name,
                status='unknown',
                expected_status='started',
                expected_generation=row['generation'],
                expected_owner_epoch=authority.epoch,
                transfers=transfers,
            )
            _settle_aurora_unknown_transfers(authority, row, transfers, profile_name=profile_name)
            return adm['status']
        except AuroraRuntimeRefusal as exc:
            if exc.reason == 'stale_generation':
                current = get_admission(row['admission_id'])
                if (current is not None
                        and current.get('owner_epoch') == authority.epoch
                        and current.get('generation') == row['generation']
                        and current.get('status') in {'terminal', 'unknown'}):
                    if current['status'] == 'unknown':
                        _settle_aurora_unknown_transfers(authority, row, transfers, profile_name=profile_name)
                    return current['status']
            raise RuntimeStoreError(exc.reason, detail=exc.detail) from exc

    def write(conn):
        _epoch(conn, authority.epoch)
        current = _admission(conn, row['admission_id'])
        if current['owner_epoch'] != authority.epoch or current['generation'] != row['generation']:
            raise RuntimeStoreError('stale_generation')
        if current['status'] in {'terminal', 'unknown'}:
            return current['status']
        if current['status'] != 'started':
            raise RuntimeStoreError('stale_generation')
        conn.execute("UPDATE session_admissions SET status='unknown' WHERE admission_id=?", (row['admission_id'],))
        # A steer it carried is never replayed: interrupted if delivered, else queued again.
        settle_steer_transfers(conn, epoch=authority.epoch, generation=row['generation'],
                               transfers=transfers, outcome='unknown')
        conn.execute('UPDATE sessions SET runtime_revision=runtime_revision+1 WHERE id=?', (row['target_session_id'],))
        return 'unknown'
    return authority.db._execute_write(write)


def _transfers(authority, live, row):
    """The steers handed to this claim (``prompt.steer_queued``), read once its execution returned."""
    if live is None:
        return None
    from gateway.session_queued_controls import steer_transfers
    with live.event_stream.lock:
        return steer_transfers(authority, row['target_session_id'], row['generation'])


async def recover_failed_settlement(authority, row):
    # A full disk, held SQLite writer, or brief Aurora control-plane restart may also block the
    # recovery stamp. Retain this owner and its captured result until the storage fence can commit;
    # never manufacture a reply.
    while True:
        try:
            from gateway.session_runtime_workers import track_mutation
            writer = track_mutation(authority, asyncio.to_thread(_mark_unknown, authority, row))
            return await asyncio.shield(writer)
        except _TRANSIENT_STORAGE_ERRORS as exc:
            if not _is_transient_storage_error(exc):
                raise
            logger.warning(
                'Recovery unknown-fence for admission %s deferred by storage (%r); retrying in 1.0s',
                row['admission_id'], exc,
            )
            await asyncio.sleep(1)


def completion_payload(row, settled, response, captured):
    # ``status`` is the message.complete contract's TurnStatus: the Desktop
    # extends a Stopped bubble to the persisted partial only on 'interrupted'.
    complete = {
        'text': response, 'content': response, 'admission_id': row['admission_id'],
        'outcome': 'cancelled' if settled['outcome'] == 'interrupted' else settled['outcome'],
        'status': {'completed': 'complete', 'interrupted': 'interrupted'}.get(
            settled['outcome'], 'error')}
    # Only the agent's reuse site sets this (never inferred from equal text): the
    # final repeats a reply the viewer already painted, so it settles in place.
    captured_result = (captured or {}).get('result') or {}
    # A gateway-owned refusal brings its own descriptor (``session_cron.execute``); every other failed
    # turn gets the one the TUI path builds from the same result, so the viewer shows the right card.
    surface = captured_result.get('error_surface')
    if not isinstance(surface, dict) and complete['status'] == 'error':
        from agent.error_surface import build_error_surface_from_result
        surface = build_error_surface_from_result(
            captured_result, provider=str(captured_result.get('provider') or ''),
            model=str(captured_result.get('model') or ''))
    if isinstance(surface, dict):
        complete['error_surface'] = surface
    if response and captured_result.get('response_reused'):
        complete['response_reused'] = True
    if captured_result.get('local_viewer'):
        if captured_result.get('response_previewed'):
            complete['response_previewed'] = True
        if captured_result.get('response_transformed'):
            complete['response_transformed'] = True
        if captured_result.get('response_transformed') or captured_result.get('response_reused'):
            # Adapter delivery is suppressed after streaming. Local viewers still need the
            # rewritten/reused final to replace or settle the already painted answer in place.
            if not response and (final := captured_result.get('final_response')):
                complete['text'] = complete['content'] = final
            if complete['text'] and captured_result.get('response_reused'):
                complete['response_reused'] = True
        if isinstance(captured_result.get('warning'), str) and captured_result['warning']:
            complete['warning'] = captured_result['warning']
        if isinstance(captured_result.get('billing_block'), dict):
            complete['billing'] = captured_result['billing_block']
        if isinstance(captured_result.get('failure_reason'), str) and captured_result['failure_reason']:
            complete['failure_reason'] = captured_result['failure_reason']
        if isinstance(captured_result.get('last_reasoning'), str) and captured_result['last_reasoning'].strip():
            complete['reasoning'] = captured_result['last_reasoning'].strip()
    # The committed row addresses of the turn: a viewer binds the streamed reply to
    # its stored row, so a transcript read racing this frame never paints it twice.
    # ``submission_id`` names whose turn it is: the sending viewer binds its optimistic
    # prompt (``user-<submission_id>``), which the queued admission ack could not name.
    # A local viewer's turn end recorded the session-cumulative stats (``session_usage.publish_usage``):
    # main's TUI read ``message.complete.usage`` for its status bar and ``/usage`` totals.
    if isinstance((captured or {}).get('session_usage'), dict):
        from gateway.session_usage import tui_usage
        complete['usage'] = tui_usage(captured['session_usage'])
    if isinstance(captured_result.get('persisted_turn'), dict):
        complete['persisted_turn'] = {**captured_result['persisted_turn'],
                                      'submission_id': row['request_id']}
    return complete


def _publish_completion(authority, live, ref, row, settled, response, captured):
    """Thread-safe half of terminal publication; the caller holds the stream lock. No SQLite write
    happens here: loop-side readers wait on this lock, so it never spans storage I/O."""
    try:
        live.controls.snapshot(ref.session_id, None)
    except Exception:
        logger.exception('Terminal control cleanup failed for admission %s', row['admission_id'])
    complete = completion_payload(row, settled, response, captured)
    notice = owner_stop_notice(captured, settled['outcome'], row)
    if notice and not complete.get('warning'):
        # ``warning`` is the slot every surface already renders on message.complete (Ink activity
        # line, Desktop toast), so a turn the owner's stop cut short says why (#134889 F1).
        complete['warning'] = notice
    live.event_stream.publish(ref.session_id, complete)


RESTART_INTERRUPT_NOTICE = ('Gateway restarting: this turn was interrupted and will not be run again. '
                            'Send your message again once Hermes reconnects.')
SHUTDOWN_INTERRUPT_NOTICE = ('Gateway shutting down: this turn was interrupted and will not be run again. '
                             'Send your message again once Hermes is back.')


def owner_stop_notice(captured, outcome, row=None):
    """The named notice for a turn the owner's restart/stop interrupted, or None. With the default
    ``agent.restart_drain_timeout: 0`` a restart interrupts in-flight turns at once; the admission
    settles ``interrupted`` and is never replayed, so the viewer is told the restart did it.
    An unattended ``row`` (cron, automation, webhook) has nobody to resend it, so it gets the
    neutral automation copy instead of resend advice (#134889 GW-20, GW-10's rule)."""
    # The cause is the one the turn recorded when it was interrupted (stop() interrupts with these
    # reasons), never the runner's flags at publication: a user Stop whose settlement was delayed
    # until after shutdown began is still the user's Stop.
    from gateway.run import _INTERRUPT_REASON_GATEWAY_RESTART, _INTERRUPT_REASON_GATEWAY_SHUTDOWN
    cause = ((captured or {}).get('result') or {}).get('interrupt_message') if outcome == 'interrupted' else None
    notice = {_INTERRUPT_REASON_GATEWAY_RESTART: RESTART_INTERRUPT_NOTICE,
              _INTERRUPT_REASON_GATEWAY_SHUTDOWN: SHUTDOWN_INTERRUPT_NOTICE}.get(cause)
    if notice is not None and row is not None:
        from gateway.session_unattended_unknown import is_unattended
        if is_unattended(row):
            from agent.turn_failure_copy import AUTOMATION_INTERRUPTED_NOTICE
            return AUTOMATION_INTERRUPTED_NOTICE
    return notice


def gateway_refusal_boundary(captured, outcome):
    """``(notice, display_metadata)`` for a failed turn the gateway itself refused with a renderable
    descriptor (``result.error_surface``: ``session_cron.execute``, ``session_policy.refused_turn_result``), else None.
    The boundary copy is ``result.refusal_notice`` when the error card already carries the sentence (a route
    refusal: ``run_turn_runner._resolution_failure_result``), else the error itself."""
    value = (captured or {}).get('result') or {}
    surface, error = value.get('error_surface'), value.get('error')
    if outcome != 'failed' or not isinstance(surface, dict) or not isinstance(error, str) or not error:
        return None
    notice = value.get('refusal_notice')
    return (notice if isinstance(notice, str) and notice else error), {'error': error, 'error_surface': dict(surface)}


def _release_media(authority, admission_id):
    """Terminal media cleanup: its own write txn after publication, never under the stream lock."""
    try:
        from gateway.session_ingress_media import release_admission_media
        release_admission_media(authority.db, admission_id)
    except Exception:
        logger.exception('Terminal media cleanup failed for admission %s', admission_id)


def commit_and_publish(authority, live, ref, row, response, outcome, captured, settlement):
    """Worker-thread settlement: redaction, encoding and the SQLite write never stall the owner loop.

    The write runs OUTSIDE ``event_stream.lock``: attach, replay, receipts and pending publication
    take that lock on the loop, and a writer held by another process (up to ``_WRITE_PATIENCE_S``)
    would stall every session behind it. Ordering is kept by ``live.settling``: from before the
    write until the completion frame is published, lock holders read this claim as still started,
    so none sees the terminal row without its completion. ``settlement`` receives the committed
    ``(settled, response)`` before publication, so a publish failure is not a lost commit.
    The caller publishes idle ``session.info`` on the loop afterwards (bot receipt wakeups are tasks).
    """
    from gateway.session_results import finish_result, prepare_result
    # Compaction, redaction and outcome flags are CPU-only.
    prepared = prepare_result(row, response, outcome, captured)
    admission_id = row['admission_id']
    # ``live`` is the drain's own entry: a delete committing on the loop after this write may
    # already have dropped it from ``authority.sessions``.
    with live.event_stream.lock:
        live.settling[admission_id] = row
    from gateway.session_fold_pending import settle_outcome
    transfers = settle_outcome(authority, row, _transfers(authority, live, row), prepared[0])
    try:
        settlement['settled'], settlement['response'] = finish_result(
            authority.db, epoch=authority.epoch, row=row, response=response, outcome=outcome,
            result=captured, prepared=prepared, transfers=transfers)
        with live.event_stream.lock:
            live.settling.pop(admission_id, None)
            _publish_completion(authority, live, ref, row, settlement['settled'], settlement['response'], captured)
    finally:
        with live.event_stream.lock:
            live.settling.pop(admission_id, None)


# Pauses between settlement attempts after a transient storage error (held writer past its
# patience, full disk, or a brief Aurora control-plane restart). Bounded: the attempts after
# the last one fall back to the unknown fence.
_SETTLE_RETRY_DELAYS_S = (0.5, 2.0, 4.0)


async def settle_with_retry(authority, live, ref, row, response, outcome, captured, settlement):
    """Commit the captured result, retrying a transient storage failure a bounded number of times.

    One locked or full write must not turn a finished answer into an ``unknown`` turn whose result
    lives only in memory. Retrying is exact: a write that committed before reporting failure is
    read back by ``finish_result``, and a failure after the commit (``settled`` set) never retries.
    A fence refusal (``RuntimeStoreError``) is not transient and is raised at once."""
    from gateway.session_runtime_workers import track_mutation
    for delay in (*_SETTLE_RETRY_DELAYS_S, None):
        try:
            return await asyncio.shield(track_mutation(authority, asyncio.to_thread(
                commit_and_publish, authority, live, ref, row, response, outcome, captured, settlement)))
        except _TRANSIENT_STORAGE_ERRORS as exc:
            if not _is_transient_storage_error(exc) or delay is None or 'settled' in settlement:
                raise
            logger.warning('Settlement of admission %s deferred by storage (%r); retrying in %.1fs',
                           row['admission_id'], exc, delay)
            await asyncio.sleep(delay)


def publish_terminal(authority, ref, row, settled, response, captured):
    """Cleanup cannot withhold a committed outcome; publication is attempted once."""
    live = authority.sessions[ref.session_id]
    with live.event_stream.lock:
        _publish_completion(authority, live, ref, row, settled, response, captured)
    # Idle follows the completion so a viewer cannot mistake a settled turn for a lost frame.
    authority._publish_pending(ref)


async def drain_deferred_rows(authority, ref):
    """[daveey t_01a1d6f94ac774a2] A settled turn is no longer parked: land the passive rows (mirror, bot-DM
    reply, gateway transcript retries) the update checkpoint deferred. Off-loop, best effort; the files wait
    for the next append or boot recovery otherwise."""
    store = getattr(getattr(authority, 'runner', None), 'session_store', None)
    drain = getattr(store, 'drain_deferred_transcript', None)
    if callable(drain) and getattr(authority, 'db', None) is not None:
        from functools import partial
        drain = partial(drain, session_db=authority.db)
    elif not callable(drain):
        from gateway.shutdown_flush import replay_deferred_rows
        drain = lambda sid: replay_deferred_rows(authority.db, sid)
    from contextlib import nullcontext
    from pathlib import Path
    home = getattr(authority, 'profile_id', None)
    try:
        # Secret-source hydration can run an external CLI (1Password, vault): the async scope loads it
        # off the owner loop, never ``bind_profile_scope`` here.
        if home:
            from gateway.run import _async_profile_runtime_scope
            scope = _async_profile_runtime_scope(Path(home))
        else:
            scope = nullcontext()  # supports ``async with``
        async with scope:
            # Each drain discovers the proven ancestors of this tip. These ids are discovery
            # anchors, not spool-source == append-destination assertions.
            for sid in dict.fromkeys((ref.session_id, authority.physical_target(ref))):
                await asyncio.to_thread(drain, sid)
    except Exception:
        logger.debug('Deferred transcript drain for %s failed', ref.session_id, exc_info=True)


async def settle_and_deliver(authority, live, ref, row, response, outcome):
    """Own settlement through delivery even if the drain's waiter is cancelled.

    Terminal media collection can scan a multi-GB transcript. Start it only after
    delivery (or a failed attempt), tracked separately so it cannot delay the FIFO.
    """
    admission_id = row['admission_id']
    settled, discarded = None, False
    try:
        settlement = {}
        try:
            # Redaction, encoding and the SQLite write run off-loop: one turn's settlement must
            # not stall every other session. Publication takes the stream lock only after
            # the write commits; this owner also outlives a cancelled drain.
            captured = authority.pending_results.get(admission_id)
            try:
                await settle_with_retry(authority, live, ref, row, response, outcome, captured, settlement)
            finally:
                if 'settled' in settlement:
                    settled, response = settlement['settled'], settlement['response']
                    authority.pending_results.pop(admission_id, None)
            # Idle follows the completion; its bot receipt wakeups are loop tasks. A delete
            # that committed while the write yielded already retired this live entry.
            if authority.sessions.get(ref.session_id) is live:
                authority._publish_pending(ref)
        except Exception:
            logger.exception(
                'Settlement or publication of admission %s failed', admission_id)
            if settled is None:
                authority.pending_results.setdefault(admission_id, {
                    'result': {'final_response': response, 'failed': outcome == 'failed'}, 'usage': {}})
                try:
                    status = await recover_failed_settlement(authority, row)
                except RuntimeStoreError:
                    # Ownership moved; this owner may only release its process-local observers.
                    authority._pause(ref, 'unknown_execution')
                    return False
                # Discard can race the off-loop recovery stamp; its terminal decision wins.
                current = await _retry_storage_read(
                    get_session_admission, authority.db, admission_id=admission_id,
                    label=f'Post-recovery lookup for admission {admission_id}',
                )
                if current is None:
                    authority._pause(ref, 'unknown_execution')
                    return False
                status = current['status']
                if status == 'unknown':
                    from gateway.session_ingress import retain_unsettled_delivery
                    retain_unsettled_delivery(authority, admission_id)
                    authority._publish_pending(ref)
                    authority._pause(ref, 'unknown_execution')
                    return False
                # A write can commit before reporting failure. Re-read its exact result off-loop
                # before taking the stream lock, then publish the terminal outcome.
                from gateway.session_results import admission_result
                captured = await _retry_storage_read(
                    admission_result, authority.db, admission_id,
                    label=f'Post-recovery result read for admission {admission_id}',
                )
                with live.event_stream.lock:
                    authority.pending_results.pop(admission_id, None)
                    settled = current
                    if captured is None:
                        # An operator discarded uncertainty while recovery yielded. There is
                        # no committed answer to replay; its queued successor may now run.
                        authority.pending_deliveries.pop(admission_id, None)
                        waiter = authority.waiters.pop(admission_id, None)
                        if waiter is not None and not waiter.done():
                            waiter.set_exception(RuntimeStoreError('unknown_execution'))
                        discarded = True
                        return True
                    response = captured['result'].get('final_response') or ''
                    publish_terminal(authority, ref, row, settled, response, captured)
        finally:
            # The stamp names a claimed, unsettled execution. Left in place, idle
            # mutations (session.updated) would carry a terminal generation and
            # a versioned viewer fence would discard them as late frames.
            with live.event_stream.lock:
                live.event_stream.execution = {}
            authority.pending_stops.pop(ref.session_id, None)
            authority.pending_stop_causes.pop(ref.session_id, None)
            authority.pending_steers.pop(ref.session_id, None)
            authority.adopted.pop(ref.session_id, None)
            from gateway.session_queued_controls import publish_transfers
            publish_transfers(authority, ref, row['generation'])
            if settled is None or discarded:
                # Uncommitted (unknown or discarded): the user is not told an answer the FIFO lost.
                authority.pending_deliveries.pop(admission_id, None)
                drop_producer_turn(authority, admission_id)
                from gateway.session_ingress import fire_post_delivery
                await fire_post_delivery(authority, admission_id)
            from gateway.session_ingress import waiter_replies
            waiter_replies(authority).pop(admission_id, None)
            if (idx := authority.__dict__.get('_admission_sessions')) is not None:
                idx.pop(admission_id, None)
            # Taken on every exit, so a turn that never settled leaves no reset for a later one.
            reset = authority.deferred_resets.pop(live.route, None)
        await authority._run_deferred_reset(live.route, reset)
        if settled is not None:
            await drain_deferred_rows(authority, ref)
        from gateway.session_ingress import deliver_settled, fire_post_delivery
        await deliver_settled(authority, admission_id)
        await fire_post_delivery(authority, admission_id)
        await authority._resolve_settled_waiter(admission_id, response)
        return True
    finally:
        # A resolution that raced this drain handed its collection here (``_resolved_unknown``):
        # honour it on every exit, settled or not.
        owed = admission_id in getattr(authority, '_drain_owned_collection', ())
        if owed:
            authority._drain_owned_collection.discard(admission_id)
        if settled is not None or owed:
            release_media_after_delivery(authority, row)


def hand_collection_to_drain(authority, admission_id):
    """The drain still owns this admission's claim: its exit queues the media collection."""
    owed = getattr(authority, '_drain_owned_collection', None)
    if owed is None:
        owed = authority._drain_owned_collection = set()
    owed.add(admission_id)


def release_media_after_delivery(authority, row):
    """Queue terminal media collection on the authority's one off-loop collector.

    Each collection can scan the whole transcript; running them one at a time bounds the worker
    threads and pooled read connections they hold however many media turns settle meanwhile.
    The collector is tracked, so shutdown and profile retirement join it. Only the admission id
    waits: the row can carry inline images and a client's whole conversation history."""
    queue = getattr(authority, '_media_release_queue', None)
    if queue is None:
        queue = authority._media_release_queue = []
    queue.append(row['admission_id'])
    task = getattr(authority, '_media_release_task', None)
    if task is None or task.done():
        from gateway.session_runtime_workers import track_mutation
        authority._media_release_task = track_mutation(authority, _collect_queued_media(authority, queue))


async def _collect_queued_media(authority, queue):
    while queue:
        await asyncio.to_thread(_release_media, authority, queue.pop(0))
