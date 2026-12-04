"""Continuation commits crossing owner lifecycle and recovery-flight cancellation."""
import asyncio
import threading

import pytest

from gateway import session_persistence_recovery as recovery
from gateway.config import GatewayConfig
from gateway.run import GatewayRunner
from gateway.session_authority import initialize_session_authority
from gateway.session_local_startup import recover_local_sessions_async
from gateway.session_runtime_workers import mutation_tasks
from persistence.core.errors import StoreUnavailable
from tests.gateway import test_persistence_resume_handoffs as helpers
from tests.waiting import async_wait_until

interrupted = helpers.interrupted


@pytest.mark.asyncio
@pytest.mark.parametrize('lifecycle', ['retiring', 'draining'])
@pytest.mark.parametrize('lost_ack', [False, True])
async def test_committed_continuation_survives_owner_handoff(
        interrupted, tmp_path, monkeypatch, lifecycle, lost_ack):
    authority, _, ref, _, calls = interrupted
    live = authority.sessions[ref.session_id]
    entered, release = threading.Event(), threading.Event()
    original = authority.persistence.admissions.admit

    def blocked(**kwargs):
        result = original(**kwargs)
        entered.set()
        assert release.wait(10)
        if lost_ack:
            raise StoreUnavailable('continuation ACK lost after commit')
        return result

    await live.claim_gate.acquire()
    try:
        with monkeypatch.context() as patch:
            patch.setattr(authority.persistence.admissions, 'admit', blocked)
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
    finally:
        release.set()
        live.claim_gate.release()
    if live.task is not None:
        await asyncio.wait_for(live.task, 10)
    rows = authority.persistence.admissions.list(session_id=ref.session_id, pending_only=False)
    assert len(rows) == 2
    assert rows[1].status == 'queued'
    assert calls == ['original']
    assert authority.runner.session_store._entries[live.route].resume_pending == lost_ack

    runner = GatewayRunner(GatewayConfig(sessions_dir=tmp_path / 'sessions'))
    restarted = await initialize_session_authority(runner, profile_id='default', instance_id='successor')
    try:
        await recover_local_sessions_async(restarted, schedule=True)
        await asyncio.wait_for(asyncio.gather(*mutation_tasks(restarted)), 10)
        restored = restarted.sessions[ref.session_id]
        await asyncio.wait_for(restored.task, 10)
        await recover_local_sessions_async(restarted, schedule=True)
        await asyncio.wait_for(asyncio.gather(*mutation_tasks(restarted)), 10)
        rows = restarted.persistence.admissions.list(session_id=ref.session_id, pending_only=False)
        assert len(rows) == 2
        assert rows[1].outcome == 'completed'
        assert len(calls) == 2
    finally:
        for handle in restarted.orphan_closes.values():
            handle.cancel()
        runner.session_store.close_all_db_handles()


@pytest.mark.asyncio
@pytest.mark.parametrize('lifecycle', ['retiring', 'draining'])
@pytest.mark.parametrize('boundary', ['list', 'admit'])
async def test_explicit_stop_still_consumes_allowance_during_handoff(
        interrupted, monkeypatch, lifecycle, boundary):
    authority, actor, ref, row, calls = interrupted
    live = authority.sessions[ref.session_id]
    entered, release = threading.Event(), threading.Event()
    original = getattr(authority.persistence.admissions, boundary)
    blocked_once = False

    def blocked(**kwargs):
        nonlocal blocked_once
        result = original(**kwargs)
        if not blocked_once:
            blocked_once = True
            entered.set()
            assert release.wait(10)
        return result

    with monkeypatch.context() as patch:
        patch.setattr(authority.persistence.admissions, boundary, blocked)
        task = asyncio.create_task(recovery.enqueue_resume(authority, live, ref, row))
        try:
            await async_wait_until(entered.is_set, timeout=10)
            await authority.interrupt(actor, ref, row['generation'])
            if lifecycle == 'retiring':
                authority.retiring = True
            else:
                authority.runner._draining = True
        finally:
            release.set()
        await asyncio.wait_for(task, 10)
    assert not authority.runner.session_store._entries[live.route].resume_pending
    assert calls == ['original']
    rows = authority.persistence.admissions.list(session_id=ref.session_id, pending_only=False)
    if boundary == 'admit':
        assert len(rows) == 2 and rows[1].outcome == 'cancelled'
    else:
        assert len(rows) == 1


@pytest.mark.asyncio
async def test_cancelled_restore_releases_single_flight(interrupted, monkeypatch):
    authority, _, ref, _, calls = interrupted
    entered, release = asyncio.Event(), asyncio.Event()
    original = recovery._restored_row

    async def blocked(*args):
        result = await original(*args)
        entered.set()
        await release.wait()
        return result

    with monkeypatch.context() as patch:
        patch.setattr(recovery, '_restored_row', blocked)
        task = asyncio.create_task(recovery.restore_resume(authority, ref))
        await asyncio.wait_for(entered.wait(), 10)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    assert not authority._persistence_restore_flights
    assert authority.runner.session_store._entries[authority.sessions[ref.session_id].route].resume_pending
    await recovery.restore_resume(authority, ref)
    await asyncio.wait_for(authority.sessions[ref.session_id].task, 10)
    assert len(calls) == 2
    assert not authority._persistence_restore_flights
