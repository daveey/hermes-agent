"""Cancellation must not release a sync tenure while an apply child is alive."""
import asyncio
import threading

import pytest

from gateway import kanban_watchers as watchers
from hermes_cli import kanban_db_connect as kbc
from hermes_cli import kanban_sync_apply_worker as worker
from hermes_cli import kanban_sync_claims as claims
from hermes_cli import kanban_sync_client as client
from tests.hermes_cli import kanban_sync_support as support


def test_cancelled_watcher_joins_real_child_before_releasing_lease(tmp_path, monkeypatch):
    home = support.kanban_home(tmp_path, monkeypatch)
    support.write_sync_config(home, True)
    with kbc.connect_closing(home / 'kanban.db'):
        pass
    started, finish = threading.Event(), threading.Event()
    children, releases = [], []
    runner = watchers.GatewayKanbanWatchersMixin()
    runner._running = True
    class Lease:
        def should_yield(self):
            return False
        def release(self):
            assert all(not process.is_alive() for process in children)
            releases.append('joined')
    monkeypatch.setattr(runner, '_kanban_singleton_lease', lambda *args: Lease())
    async def acquire(lease):
        return True
    monkeypatch.setattr(runner, '_acquire_kanban_lease', acquire)
    def loop(keep_running):
        claims.loop_started()
        try:
            with kbc.connect_closing(home / 'kanban.db') as conn:
                instance = worker.current_worker(conn)
                children.append(instance.process)
                assert claims.loop_running_here()
                started.set()
                assert finish.wait(30)
                assert not keep_running()
        finally:
            claims.loop_stopped()
    monkeypatch.setattr(client, 'run_forever', loop)
    async def trial():
        task = asyncio.create_task(runner._kanban_sync_watcher())
        try:
            assert await asyncio.to_thread(started.wait, 30)
            task.cancel()
            await asyncio.sleep(0)
            assert not releases
            assert children[0].is_alive()
            task.cancel()
            await asyncio.sleep(0)
            assert not releases
        finally:
            finish.set()
        with pytest.raises(asyncio.CancelledError):
            await task
    try:
        asyncio.run(trial())
        assert releases == ['joined']
        assert not claims.loop_running_here()
    finally:
        finish.set()
        claims.loop_abandoned()
