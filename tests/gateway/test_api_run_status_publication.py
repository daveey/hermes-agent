"""Durable API run publication stays ordered, off-loop and uncertain-ACK safe."""
from __future__ import annotations

import asyncio
import copy
import threading
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from gateway.platforms import api_server_runs as runs
from gateway.platforms.api_run_state.publication import StatusPublication
from persistence.core.errors import StoreUnavailable
from tests.waiting import async_wait_until


class RecordingStore:
    def __init__(self):
        self.entered = threading.Event()
        self.release = threading.Event()
        self.rows = []
        self.threads = []
        self.closed = False

    def update_status(self, run_id, status):
        assert not self.closed
        self.threads.append(threading.get_ident())
        self.entered.set()
        assert self.release.wait(10), 'publication fixture did not release'
        self.rows.append((run_id, copy.deepcopy(status)))

    def close(self):
        self.closed = True


def adapter_state(store):
    adapter = SimpleNamespace()
    runs._initialize_run_state(adapter, store_factory=lambda: store)
    adapter.name = 'fixture'
    adapter._set_run_status = lambda *a, **k: runs._set_run_status(adapter, *a, **k)
    adapter._release_run_owner_if_forgotten = lambda run_id: runs._release_run_owner_if_forgotten(adapter, run_id)
    adapter._run_idempotency_ids.add('run')
    return adapter


@pytest.mark.asyncio
async def test_worker_and_loop_snapshots_are_ordered_detached_and_terminal_sealed():
    store = RecordingStore()
    adapter = adapter_state(store)
    loop_thread = threading.get_ident()
    usage = {'tokens': [1]}
    try:
        first = adapter._set_run_status('run', 'running', usage=usage)
        await async_wait_until(store.entered.is_set)
        usage['tokens'].append(2)
        first['usage']['tokens'].append(3)
        # A synchronous worker callback must enqueue, never wait for blocked CP.
        await asyncio.wait_for(asyncio.to_thread(
            adapter._set_run_status, 'run', 'waiting_for_approval', approval={'id': 'a'}), 2)
        adapter._set_run_status('run', 'completed', output='done')
        late = adapter._set_run_status('run', 'waiting_for_approval', approval={'id': 'late'})
        assert late['status'] == 'completed'
        waiter = asyncio.create_task(runs._flush_run_status(adapter, 'run'))
        await asyncio.sleep(0)
        assert not waiter.done()
        assert store.rows == []
        store.release.set()
        terminal = await asyncio.wait_for(waiter, 3)
        assert terminal['status'] == 'completed'
        assert [row['status'] for _, row in store.rows] == ['running', 'waiting_for_approval', 'completed']
        assert store.rows[0][1]['usage'] == {'tokens': [1]}
        assert store.rows[-1][1]['usage'] == {'tokens': [1]}
        assert set(store.threads) - {loop_thread} == set(store.threads)
    finally:
        store.release.set()
        await asyncio.to_thread(runs._close_run_state, adapter)
    assert store.closed


@pytest.mark.asyncio
async def test_unknown_ack_fences_following_writes_without_replay_or_compensation():
    store = RecordingStore()
    store.release.set()
    adapter = adapter_state(store)
    original = store.update_status

    def committed_but_lost(run_id, status):
        original(run_id, status)
        raise StoreUnavailable('committed, acknowledgement lost')

    store.update_status = committed_but_lost
    try:
        adapter._set_run_status('run', 'running')
        with pytest.raises(StoreUnavailable):
            await runs._flush_run_status(adapter, 'run')
        adapter._set_run_status('run', 'completed', output='must not publish')
        with pytest.raises(StoreUnavailable):
            await runs._flush_run_status(adapter, 'run')
        assert [row['status'] for _, row in store.rows] == ['running']
        # A poisoned run does not prevent an unrelated run's acknowledged write.
        adapter._run_idempotency_ids.add('other')
        store.update_status = original
        adapter._set_run_status('other', 'completed')
        await runs._flush_run_status(adapter, 'other')
        assert [run_id for run_id, _ in store.rows] == ['run', 'other']
    finally:
        await asyncio.to_thread(runs._close_run_state, adapter)


@pytest.mark.asyncio
async def test_cancelled_waiter_keeps_write_custody_until_off_loop_close():
    store = RecordingStore()
    adapter = adapter_state(store)
    try:
        adapter._set_run_status('run', 'completed')
        await async_wait_until(store.entered.is_set)
        waiter = asyncio.create_task(runs._flush_run_status(adapter, 'run'))
        await asyncio.sleep(0)
        waiter.cancel()
        with pytest.raises(asyncio.CancelledError):
            await waiter
        close = asyncio.create_task(asyncio.to_thread(runs._close_run_state, adapter))
        await async_wait_until(lambda: adapter._run_status_publication._closed)
        assert not close.done()
        assert not store.closed
        with pytest.raises(StoreUnavailable):
            adapter._set_run_status('run', 'completed', output='late')
        store.release.set()
        await asyncio.wait_for(close, 3)
        assert len(store.rows) == 1
        assert store.closed
    finally:
        store.release.set()
        await asyncio.to_thread(runs._close_run_state, adapter)


@pytest.mark.asyncio
@pytest.mark.parametrize('cancel', [None, 'stop', 'shutdown'])
async def test_terminal_sse_and_retirement_wait_for_ack(monkeypatch, cancel):
    store = RecordingStore()
    adapter = adapter_state(store)
    adapter._set_run_status('run', 'running')
    store.release.set()
    await runs._flush_run_status(adapter, 'run')
    store.release.clear()
    store.entered.clear()
    adapter._run_streams['run'] = stream = runs._RunStream()
    run = runs._RunLaunch(adapter, 'run', stream, 'sid', None, False, 'hello', [], True, {}, None)
    from gateway.platforms import api_server_bot_chat

    async def settled(*args, **kwargs):
        return {'status': 'settled', 'reply': 'done'}

    monkeypatch.setattr(api_server_bot_chat, 'await_live_delivery', settled)
    task = asyncio.create_task(runs._execute_run_via_live_owner(
        adapter, run, None, {'delivery_id': 'delivery'}, _api_server=MagicMock()))
    try:
        await async_wait_until(store.entered.is_set)
        assert not task.done()
        assert not stream.terminal
        assert not any(event and event['event'] == 'run.completed' for _, event in stream.backlog)
        assert 'run' in adapter._run_streams
        if cancel:
            if cancel == 'shutdown':
                runs._mark_shutdown_interrupted_runs(adapter, ['run'])
            task.cancel()
        store.release.set()
        if cancel:
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(task, 3)
        else:
            await asyncio.wait_for(task, 3)
        terminals = [event['event'] for _, event in stream.backlog
                     if event and event['event'].startswith('run.')]
        assert terminals == ['run.completed']
        assert stream.terminal
        assert store.rows[-1][1]['status'] == 'completed'
    finally:
        store.release.set()
        try:
            await task
        except asyncio.CancelledError:
            pass
        await asyncio.to_thread(runs._close_run_state, adapter)


def test_publication_close_fences_all_future_submissions():
    publication = StatusPublication()
    publication.close()
    with pytest.raises(StoreUnavailable):
        publication.submit(RecordingStore(), 'run', {'status': 'running'})
