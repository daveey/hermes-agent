"""Recovery scheduling at Stop, lost-ACK and fresh-owner boundaries."""
import asyncio
import threading
from unittest.mock import Mock

import pytest
import pytest_asyncio

from gateway.config import GatewayConfig
from gateway.run import GatewayRunner
from gateway.session_authority import admission_row, initialize_session_authority
from gateway.session_contract import SessionActor, Submission
from gateway.session_local import create_local_session
from gateway import session_persistence_recovery as recovery
from persistence.core.errors import StoreUnavailable
from tests.waiting import async_wait_until


@pytest_asyncio.fixture
async def interrupted(tmp_path, monkeypatch):
    monkeypatch.setenv('HERMES_HOME', str(tmp_path))
    runner = GatewayRunner(GatewayConfig(sessions_dir=tmp_path / 'sessions'))
    authority = await initialize_session_authority(runner, profile_id='default', instance_id='owner')
    actor = SessionActor('human', 'default', frozenset({
        'session:create', 'session:submit', 'session:read', 'session:control'}), 'desktop')
    ref = create_local_session(authority, actor, dict(request_id='chat', source='gui', model='fixture', toolsets=[]))
    await authority.attach(actor, ref)
    calls = []

    async def execute(owner, target, row):
        calls.append(row['request_id'])
        if len(calls) == 1:
            owner.pending_results[row['admission_id']] = {'result': {
                'failure_reason': 'session_persistence_failed:unreachable', 'failed': True,
                'interrupted': True, 'resume_pending': True, 'error': 'connection refused'}, 'usage': {}}
        return ''

    async def defer(*args):
        return False

    monkeypatch.setattr('gateway.session_finite.execute_finite_admission', execute)
    # Freeze the cut after the known result settled but before its continuation admitted.
    with monkeypatch.context() as patch:
        patch.setattr(recovery, 'prepare_resume', defer)
        receipt = await authority.submit(actor, Submission('original', ref, {'text': 'work'}, 'queue'))
        await asyncio.wait_for(authority.sessions[ref.session_id].task, 10)
    live = authority.sessions[ref.session_id]
    await runner.async_session_store.mark_resume_pending(
        live.route, reason='persistence_unreachable:' + receipt.admission_id)
    live.resume_pending = True
    row = admission_row(authority.persistence.admissions.get(admission_id=receipt.admission_id))
    yield authority, actor, ref, row, calls
    runner.session_store.close_all_db_handles()


@pytest.mark.asyncio
@pytest.mark.parametrize('lifecycle', ['retiring', 'draining'])
@pytest.mark.parametrize('boundary', ['get', 'settled_result', 'list'])
async def test_successful_validation_handoff_preserves_unconsumed_marker(
        interrupted, tmp_path, monkeypatch, lifecycle, boundary):
    authority, _, ref, row, calls = interrupted
    live = authority.sessions[ref.session_id]
    entered, release = threading.Event(), threading.Event()
    original = getattr(authority.persistence.admissions, boundary)

    def blocked(*args, **kwargs):
        result = original(*args, **kwargs)
        entered.set()
        assert release.wait(10)
        return result

    with monkeypatch.context() as patch:
        patch.setattr(authority.persistence.admissions, boundary, blocked)
        task = asyncio.create_task(recovery.restore_resume(authority, ref))
        try:
            await async_wait_until(entered.is_set, timeout=10)
            if lifecycle == 'retiring':
                authority.retiring = True
            else:
                authority.runner._draining = True
        finally:
            release.set()
        await asyncio.wait_for(task, 10)
    entry = authority.runner.session_store._entries[live.route]
    assert entry.resume_pending
    assert entry.resume_reason == 'persistence_unreachable:' + row['admission_id']
    assert len(authority.persistence.admissions.list(session_id=ref.session_id, pending_only=False)) == 1
    assert calls == ['original']
    assert not live.resume_pending
    # A genuinely fresh owner still has custody and consumes the allowance once.
    runner = GatewayRunner(GatewayConfig(sessions_dir=tmp_path / 'sessions'))
    restarted = await initialize_session_authority(runner, profile_id='default', instance_id='successor')
    try:
        restored = restarted.sessions[ref.session_id]
        await recovery.restore_resume(restarted, ref)
        await asyncio.wait_for(restored.task, 10)
        assert len(calls) == 2
        assert not runner.session_store._entries[restored.route].resume_pending
    finally:
        for handle in restarted.orphan_closes.values():
            handle.cancel()
        runner.session_store.close_all_db_handles()


@pytest.mark.asyncio
async def test_overlapping_restore_schedules_do_not_cancel_continuation(interrupted, monkeypatch):
    authority, _, ref, _, calls = interrupted
    live = authority.sessions[ref.session_id]
    entered, release = asyncio.Event(), asyncio.Event()
    original = recovery._restored_row
    reads = 0

    async def blocked(*args):
        nonlocal reads
        reads += 1
        result = await original(*args)
        if reads == 1:
            entered.set()
            await release.wait()
        return result

    await live.claim_gate.acquire()
    try:
        with monkeypatch.context() as patch:
            patch.setattr(recovery, '_restored_row', blocked)
            recovery.schedule_restored_resume(authority, live, ref)
            await asyncio.wait_for(entered.wait(), 10)
            first = set(authority._mutation_tasks)
            recovery.schedule_restored_resume(authority, live, ref)
            second = set(authority._mutation_tasks) - first
            await asyncio.wait_for(asyncio.gather(*second), 10)
            release.set()
            await asyncio.wait_for(asyncio.gather(*first), 10)
    finally:
        release.set()
        live.claim_gate.release()
    await asyncio.wait_for(live.task, 10)
    rows = authority.persistence.admissions.list(session_id=ref.session_id, pending_only=False)
    assert len(rows) == 2
    assert rows[1].outcome == 'completed'
    assert len(calls) == 2
    assert reads == 1
    # A completed flight releases its registration; replay is now a no-op.
    await recovery.restore_resume(authority, ref)
    assert len(calls) == 2


@pytest.mark.asyncio
@pytest.mark.parametrize('boundary', ['read', 'admit'])
async def test_stop_during_remote_boundary_suppresses_resume(interrupted, monkeypatch, boundary):
    authority, actor, ref, row, calls = interrupted
    live = authority.sessions[ref.session_id]
    entered, release = threading.Event(), threading.Event()
    original = getattr(authority.persistence.admissions, 'list' if boundary == 'read' else 'admit')

    blocked_once = False

    def blocked(*args, **kwargs):
        nonlocal blocked_once
        result = original(*args, **kwargs)
        if not blocked_once:
            blocked_once = True
            entered.set()
            assert release.wait(10)
        return result

    with monkeypatch.context() as patch:
        patch.setattr(authority.persistence.admissions, 'list' if boundary == 'read' else 'admit', blocked)
        task = asyncio.create_task(recovery.enqueue_resume(authority, live, ref, row))
        try:
            await async_wait_until(entered.is_set, timeout=10)
            await authority.interrupt(actor, ref, row['generation'])
        finally:
            release.set()
        await asyncio.wait_for(task, 10)
    if live.task is not None:
        await asyncio.wait_for(live.task, 10)
    rows = authority.persistence.admissions.list(session_id=ref.session_id, pending_only=False)
    assert calls == ['original']
    assert len(rows) == (1 if boundary == 'read' else 2)
    if boundary == 'admit':
        assert rows[1].outcome == 'cancelled'
    assert not live.resume_pending


@pytest.mark.asyncio
async def test_lost_admission_ack_repairs_scheduler_without_second_attempt(interrupted, monkeypatch):
    authority, _, ref, _, calls = interrupted
    original = authority.persistence.admissions.admit
    writes = []

    def lost_ack(**kwargs):
        result = original(**kwargs)
        writes.append(result[0].admission_id)
        raise StoreUnavailable('response lost after commit')

    # No live FIFO is draining at this restored-marker cut. The failed ACK never
    # reaches admit_automation's after callback, so recovery must schedule the row.
    monkeypatch.setattr(authority.persistence.admissions, 'admit', lost_ack)
    await asyncio.wait_for(recovery.restore_resume(authority, ref), 15)
    await asyncio.wait_for(authority.sessions[ref.session_id].task, 10)
    assert len(writes) == 1
    assert len(calls) == 2
    await recovery.restore_resume(authority, ref)
    assert len(calls) == 2
    assert not authority.runner.session_store._entries[authority.sessions[ref.session_id].route].resume_pending


@pytest.mark.asyncio
async def test_failed_marker_clear_keeps_cache_retryable(interrupted, monkeypatch):
    authority, _, ref, _, _ = interrupted
    live = authority.sessions[ref.session_id]
    store = authority.runner.session_store
    entry = store._entries[live.route]
    before = (entry.resume_reason, entry.last_resume_marked_at)
    with monkeypatch.context() as patch:
        patch.setattr(store, '_save', Mock(side_effect=StoreUnavailable('backend unreachable')))
        with pytest.raises(StoreUnavailable):
            await authority.runner.async_session_store.clear_resume_pending(live.route)
    assert entry.resume_pending
    assert (entry.resume_reason, entry.last_resume_marked_at) == before
    assert await authority.runner.async_session_store.clear_resume_pending(live.route)
    assert not entry.resume_pending


@pytest.mark.asyncio
@pytest.mark.parametrize('reason', ['restart_interrupted', 'restart_timeout', 'shutdown_timeout'])
async def test_legacy_restart_marker_does_not_wrap_canonical_fifo(interrupted, tmp_path, reason):
    authority, _, ref, _, calls = interrupted
    route = authority.sessions[ref.session_id].route
    await authority.runner.async_session_store.mark_resume_pending(route, reason=reason)
    runner = GatewayRunner(GatewayConfig(sessions_dir=tmp_path / 'sessions'))
    restarted = await initialize_session_authority(runner, profile_id='default', instance_id='successor')
    try:
        restored = restarted.sessions[ref.session_id]
        entry = runner.session_store._entries[restored.route]
        # Canonical FIFO decisions already cover graceful interruption and unknown
        # work. A legacy marker must not rewrite its first queued human input.
        assert not entry.resume_pending, entry.to_dict()
        assert entry.resume_reason is None, entry.to_dict()
        assert calls == ['original']
    finally:
        for handle in restarted.orphan_closes.values():
            handle.cancel()
        runner.session_store.close_all_db_handles()


@pytest.mark.asyncio
@pytest.mark.parametrize('boundary', ['get', 'settled_result'])
@pytest.mark.parametrize('read_error', [False, True])
async def test_fresh_owner_stop_during_restore_reads(interrupted, tmp_path, monkeypatch, boundary, read_error):
    _, actor, ref, _, calls = interrupted
    runner = GatewayRunner(GatewayConfig(sessions_dir=tmp_path / 'sessions'))
    restarted = await initialize_session_authority(runner, profile_id='default', instance_id='successor')
    entered, release = threading.Event(), threading.Event()
    original = getattr(restarted.persistence.admissions, boundary)

    def blocked(*args, **kwargs):
        result = original(*args, **kwargs)
        entered.set()
        assert release.wait(10)
        if read_error:
            raise StoreUnavailable('read ACK lost during Stop')
        return result

    try:
        live = restarted.sessions[ref.session_id]
        assert not live.resume_pending
        with monkeypatch.context() as patch:
            patch.setattr(restarted.persistence.admissions, boundary, blocked)
            task = asyncio.create_task(recovery.restore_resume(restarted, ref))
            try:
                await async_wait_until(entered.is_set, timeout=10)
                await restarted.interrupt(actor, ref, restarted._handle(ref).execution_generation)
            finally:
                release.set()
            await asyncio.wait_for(task, 10)
        if live.task is not None:
            await asyncio.wait_for(live.task, 10)
        assert calls == ['original']
        assert not live.resume_pending
        assert not runner.session_store._entries[live.route].resume_pending
    finally:
        release.set()
        for handle in restarted.orphan_closes.values():
            handle.cancel()
        runner.session_store.close_all_db_handles()


@pytest.mark.asyncio
async def test_recovery_retries_marker_clear_and_reconciles_live_state(interrupted, monkeypatch):
    from gateway.session_local import local_session_info
    authority, _, ref, _, calls = interrupted
    live = authority.sessions[ref.session_id]
    store = authority.runner.session_store
    original = store.clear_resume_pending
    clears = []

    def fail_once(route):
        clears.append(route)
        if len(clears) == 1:
            raise StoreUnavailable('connection refused during marker clear')
        return original(route)

    monkeypatch.setattr(store, 'clear_resume_pending', fail_once)
    task = asyncio.create_task(recovery.restore_resume(authority, ref))
    await async_wait_until(lambda: len(clears) == 1, timeout=10)
    assert not live.resume_pending
    assert not local_session_info(authority, ref)['resume_pending']
    await asyncio.wait_for(task, 15)
    await asyncio.wait_for(live.task, 10)
    await async_wait_until(lambda: not store._entries[live.route].resume_pending, timeout=10)
    assert len(calls) == 2
    assert len(clears) >= 2
    assert not store._entries[live.route].resume_pending
    assert not live.resume_pending
    assert not local_session_info(authority, ref)['resume_pending']
    await recovery.restore_resume(authority, ref)
    assert len(calls) == 2


@pytest.mark.asyncio
async def test_clear_retry_preserves_a_successor_marker(interrupted, monkeypatch):
    authority, _, ref, row, _ = interrupted
    live = authority.sessions[ref.session_id]
    store = authority.runner.session_store
    original = store.clear_resume_pending
    clears = []

    def fail_once(route):
        clears.append(route)
        raise StoreUnavailable('connection refused')

    monkeypatch.setattr(store, 'clear_resume_pending', fail_once)
    task = asyncio.create_task(recovery._clear_marker(authority, live, ref, row))
    await async_wait_until(lambda: bool(clears), timeout=10)
    await authority.runner.async_session_store.mark_resume_pending(live.route, reason='persistence_unreachable:new')
    live.resume_pending = True
    monkeypatch.setattr(store, 'clear_resume_pending', original)
    await asyncio.wait_for(task, 10)
    from gateway.session_runtime_workers import mutation_tasks
    await asyncio.wait_for(asyncio.gather(*list(mutation_tasks(authority))), 10)
    assert len(clears) == 1
    assert store._entries[live.route].resume_reason == 'persistence_unreachable:new'
    assert live.resume_pending


@pytest.mark.asyncio
async def test_clear_failure_is_bounded_and_later_success_cannot_leave_live_stuck(interrupted, monkeypatch):
    from gateway.session_local import local_session_info
    authority, _, ref, row, _ = interrupted
    live = authority.sessions[ref.session_id]
    store = authority.runner.session_store
    monkeypatch.setattr('gateway.run._auto_continue_freshness_window', lambda: 0)
    with monkeypatch.context() as patch:
        failed = Mock(side_effect=StoreUnavailable('connection refused'))
        patch.setattr(store, 'clear_resume_pending', failed)
        await asyncio.wait_for(recovery._clear_marker(authority, live, ref, row), 10)
        assert failed.call_count == 1
    assert store._entries[live.route].resume_pending
    assert not local_session_info(authority, ref)['resume_pending']
    await authority.runner.async_session_store.clear_resume_pending(live.route)
    assert not store._entries[live.route].resume_pending
    assert not live.resume_pending


@pytest.mark.asyncio
@pytest.mark.parametrize('boundary', ['get', 'settled_result'])
async def test_restore_retries_failed_validation_read(interrupted, monkeypatch, boundary):
    authority, _, ref, _, calls = interrupted
    live = authority.sessions[ref.session_id]
    live.resume_pending = False
    original = getattr(authority.persistence.admissions, boundary)
    reads = []

    def fail_once(*args, **kwargs):
        reads.append(True)
        if len(reads) == 1:
            raise StoreUnavailable('connection refused')
        return original(*args, **kwargs)

    monkeypatch.setattr(authority.persistence.admissions, boundary, fail_once)
    await asyncio.wait_for(recovery.restore_resume(authority, ref), 15)
    await asyncio.wait_for(live.task, 10)
    assert len(reads) >= 2
    assert len(calls) == 2
    assert not live.resume_pending


@pytest.mark.asyncio
async def test_cleanup_outage_does_not_hold_normal_fifo(interrupted, monkeypatch):
    from gateway.session_runtime_workers import mutation_tasks
    authority, actor, ref, _, calls = interrupted
    live = authority.sessions[ref.session_id]
    store = authority.runner.session_store
    original = store.clear_resume_pending
    monkeypatch.setattr('gateway.run._auto_continue_freshness_window', lambda: 60)

    async def execute(owner, target, row):
        calls.append(row['request_id'])
        if row['request_id'] == 'second':
            owner.pending_results[row['admission_id']] = {'result': {
                'failure_reason': 'session_persistence_failed:unreachable', 'failed': True}, 'usage': {}}
        return ''

    monkeypatch.setattr('gateway.session_finite.execute_finite_admission', execute)
    monkeypatch.setattr(store, 'clear_resume_pending', Mock(side_effect=StoreUnavailable('connection refused')))
    try:
        await authority.submit(actor, Submission('second', ref, {'text': 'next work'}, 'queue'))
        # Real drain must finish its admitted continuation before cleanup is restored.
        await asyncio.wait_for(asyncio.shield(live.task), 10)
        assert len(calls) == 3
        assert calls[2].startswith('["persistence-resume",')
        assert not live.resume_pending
    finally:
        monkeypatch.setattr(store, 'clear_resume_pending', original)
        await asyncio.wait_for(asyncio.gather(*list(mutation_tasks(authority))), 10)


@pytest.mark.asyncio
@pytest.mark.parametrize('boundary', ['retire', 'drain', 'replaced_marker'])
async def test_restore_read_retry_yields_to_owner_lifecycle(interrupted, monkeypatch, boundary):
    authority, _, ref, _, calls = interrupted
    live = authority.sessions[ref.session_id]
    failed = Mock(side_effect=StoreUnavailable('connection refused'))
    monkeypatch.setattr(authority.persistence.admissions, 'get', failed)
    task = asyncio.create_task(recovery.restore_resume(authority, ref))
    await async_wait_until(lambda: failed.call_count > 0, timeout=10)
    if boundary == 'retire':
        authority.retiring = True
    elif boundary == 'drain':
        authority.runner._draining = True
    else:
        await authority.runner.async_session_store.mark_resume_pending(live.route, reason='persistence_unreachable:new')
    await asyncio.wait_for(task, 10)
    assert failed.call_count == 1
    assert calls == ['original']
    assert authority.runner.session_store._entries[live.route].resume_pending
    assert live.resume_pending == (boundary == 'replaced_marker')


@pytest.mark.asyncio
@pytest.mark.parametrize('boundary', ['retire', 'drain'])
async def test_cleanup_retry_yields_to_owner_shutdown(interrupted, monkeypatch, boundary):
    from gateway.session_runtime_workers import mutation_tasks
    authority, _, ref, row, _ = interrupted
    live = authority.sessions[ref.session_id]
    failed = Mock(side_effect=StoreUnavailable('connection refused'))
    monkeypatch.setattr(authority.runner.session_store, 'clear_resume_pending', failed)
    await recovery._clear_marker(authority, live, ref, row)
    if boundary == 'retire':
        authority.retiring = True
    else:
        authority.runner._draining = True
    await asyncio.wait_for(asyncio.gather(*list(mutation_tasks(authority))), 10)
    assert failed.call_count == 1
    assert not live.resume_pending
    assert authority.runner.session_store._entries[live.route].resume_pending


@pytest.mark.asyncio
async def test_startup_publication_on_fresh_owner_resumes_once(interrupted, tmp_path):
    from gateway.session_local_startup import recover_local_sessions_async
    from gateway.session_runtime_workers import mutation_tasks
    authority, _, ref, row, calls = interrupted
    runner = GatewayRunner(GatewayConfig(sessions_dir=tmp_path / 'sessions'))
    restarted = await initialize_session_authority(runner, profile_id='default', instance_id='successor')
    try:
        assert restarted is not authority
        restored = restarted.sessions[ref.session_id]
        entry = runner.session_store._entries[restored.route]
        assert entry.resume_pending, entry.to_dict()
        assert entry.resume_reason.startswith('persistence_unreachable:'), entry.to_dict()
        saved = restarted.persistence.admissions.get(admission_id=row['admission_id'])
        assert saved.status == 'terminal' and saved.outcome == 'interrupted', saved
        await recover_local_sessions_async(restarted, schedule=True)
        pending = list(mutation_tasks(restarted))
        if pending:
            await asyncio.wait_for(asyncio.gather(*pending), 10)
        await async_wait_until(lambda: len(calls) == 2, timeout=10)
        await asyncio.wait_for(restarted.sessions[ref.session_id].task, 10)
        await recover_local_sessions_async(restarted, schedule=True)
        pending = list(mutation_tasks(restarted))
        if pending:
            await asyncio.wait_for(asyncio.gather(*pending), 10)
        assert len(calls) == 2
        rows = restarted.persistence.admissions.list(session_id=ref.session_id, pending_only=False)
        assert len(rows) == 2 and rows[1].outcome == 'completed'
    finally:
        for handle in restarted.orphan_closes.values():
            handle.cancel()
        runner.session_store.close_all_db_handles()
