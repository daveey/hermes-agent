"""Bound native recovery readers while retaining profile, publication and join custody."""
import asyncio
from contextvars import ContextVar
from types import SimpleNamespace
import threading

import pytest

from tests.gateway import test_native_recovery_owner_selection as owner_fixtures

recovery = owner_fixtures.recovery


@pytest.mark.asyncio
async def test_native_membership_reads_overlap_with_scope_and_keep_binding_order(recovery, monkeypatch):
    from gateway.run_runtime import recover_profile_native_sessions
    from hermes_constants import get_hermes_home

    r = recovery
    authority = r.authorities[r.root]
    original = authority.persistence.sessions.owns_session
    barrier = threading.Barrier(2)
    observations = []
    loop_thread = threading.get_ident()

    def owns(sid):
        observations.append((sid, get_hermes_home(), threading.get_ident()))
        if sid in {'queued-tip', 'unknown'}:
            barrier.wait(timeout=5)
        return original(sid)

    monkeypatch.setattr(authority.persistence.sessions, 'owns_session', owns)
    await recover_profile_native_sessions(r.runner, authority)
    assert all(home == r.root and thread != loop_thread for _, home, thread in observations)
    assert [sid for sid, _, _ in authority.recover_native_sessions.call_args.args[0]] == ['queued', 'unknown']


@pytest.mark.asyncio
async def test_cancelled_native_scan_joins_readers_without_publication(recovery, monkeypatch):
    from gateway.run_runtime import recover_profile_native_sessions
    from gateway.session_runtime_workers import mutation_tasks

    r = recovery
    authority = r.authorities[r.root]
    entered, release = asyncio.Event(), threading.Event()
    loop = asyncio.get_running_loop()

    def pending(**kwargs):
        loop.call_soon_threadsafe(entered.set)
        assert release.wait(5)
        return {'queued'}

    monkeypatch.setattr(authority.persistence.admissions, 'pending_targets', pending)
    task = asyncio.create_task(recover_profile_native_sessions(r.runner, authority))
    try:
        await asyncio.wait_for(entered.wait(), 5)
        task.cancel()
        # A loop turn delivers cancellation but must not release the reader's store custody.
        tick = asyncio.Event()
        loop.call_soon(tick.set)
        await tick.wait()
        task.cancel()
        second_tick = asyncio.Event()
        loop.call_soon(second_tick.set)
        await second_tick.wait()
        assert not task.done()
        assert mutation_tasks(authority)
        authority.recover_native_sessions.assert_not_called()
    finally:
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await task
    assert not mutation_tasks(authority)
    assert r.detached == []
    authority.recover_native_sessions.assert_not_called()


@pytest.mark.parametrize('queued_kind', ['native', 'viewer'])
@pytest.mark.parametrize('batch_targets', [False, True])
@pytest.mark.asyncio
async def test_native_validation_prefetches_rows_off_loop_but_checks_every_queued_sender(monkeypatch, queued_kind, batch_targets):
    from gateway.session_authority import SessionAuthority

    marker = ContextVar('native_batch_fixture', default=None)
    token = marker.set('owner')
    authority = object.__new__(SessionAuthority)
    authority.profile_id = 'fixture'
    authority.runner = SimpleNamespace()
    authority.sessions = {}
    loop_thread = threading.get_ident()
    barrier = threading.Barrier(2)
    reads, checks, schedules = [], [], []

    def rows(*, session_id, pending_only):
        assert threading.get_ident() != loop_thread
        assert marker.get() == 'owner'
        assert pending_only is False
        barrier.wait(timeout=5)
        reads.append(session_id)
        # A terminal native envelope remains necessary when viewer work is pending.
        payload = ({'native_text_v1': session_id + '-queued'} if queued_kind == 'native'
                   else {'local_input_v1': session_id})
        return [dict(status='terminal', payload={'native_text_v1': session_id}),
                dict(status='queued', payload=payload)]

    authority.persistence = SimpleNamespace(admissions=SimpleNamespace(list=rows))
    authority.physical_target = lambda ref: ref.session_id + '-tip'
    target_reads = []
    if batch_targets:
        def tips(ids):
            assert threading.get_ident() != loop_thread and marker.get() == 'owner'
            target_reads.append(tuple(ids))
            return {sid: sid + '-tip' for sid in ids}
        authority.persistence.lineage = SimpleNamespace(tips=tips)
        authority.physical_target = lambda ref: pytest.fail('per-route forward-tip scan')
    authority._require_admission_open = lambda: None
    authority._schedule = lambda ref: schedules.append((ref.session_id, threading.get_ident()))
    monkeypatch.setattr('gateway.session_authority.admission_row', lambda row: row)

    async def check(runner, payload, target, source, adapter):
        checks.append((payload['native_text_v1'], target, threading.get_ident()))
        return source, 'route-' + target

    monkeypatch.setattr('gateway.session_envelope.check_native_route', check)
    viewer_checks = []
    monkeypatch.setattr('gateway.session_operator.check_local_input',
                        lambda owner, ref, row, **kw: viewer_checks.append((ref.session_id, threading.get_ident())))
    try:
        result = await authority.recover_native_sessions([('a', object(), None), ('b', object(), None)])
    finally:
        marker.reset(token)
    assert result == {'a': 'ready', 'b': 'ready'}
    assert sorted(reads) == ['a', 'b']
    if queued_kind == 'native':
        assert checks == [(sid + '-queued', sid + '-tip', loop_thread)
                          for sid in ('a', 'b') for _ in range(2)]
        assert viewer_checks == []
    else:
        assert checks == [(sid, sid + '-tip', loop_thread) for sid in ('a', 'b')]
        assert viewer_checks == [('a', loop_thread), ('b', loop_thread)]
    assert schedules == [('a', loop_thread), ('b', loop_thread)]
    assert target_reads == ([('a', 'b')] if batch_targets else [])
