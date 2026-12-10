"""Passive subscriptions are observable but do not keep a retiring gateway busy."""

import asyncio
from contextlib import asynccontextmanager
from types import SimpleNamespace

import pytest

from gateway import restart_when_idle, run_notifications


@pytest.mark.asyncio
@pytest.mark.parametrize("notify_on_complete", [False, True])
async def test_process_watcher_only_reserves_future_turn_when_requested(monkeypatch, notify_on_complete):
    entered = asyncio.Event()
    release = asyncio.Event()

    @asynccontextmanager
    async def scope():
        yield

    async def resolve_scope(*args):
        return scope()

    async def watch(watcher):
        entered.set()
        await release.wait()

    runner = SimpleNamespace(_watch_process=watch, _awaitable_work_count=lambda: 0)
    monkeypatch.setattr(run_notifications, "completion_event_scope_or_refuse", resolve_scope)
    monkeypatch.setattr(restart_when_idle, "delegation_units", lambda now: [])
    monkeypatch.setattr(restart_when_idle, "queued_notice_units", lambda runner: [])
    watcher = {"session_id": "passive-stream", "notify_on_complete": notify_on_complete}
    task = asyncio.create_task(run_notifications.GatewayNotificationsMixin._run_process_watcher(runner, watcher))
    try:
        await asyncio.wait_for(entered.wait(), timeout=5)
        assert runner._live_process_watchers == {"passive-stream"}
        assert restart_when_idle._idle(runner) is not notify_on_complete
        if not notify_on_complete:
            assert await asyncio.wait_for(restart_when_idle.await_idle(runner), timeout=5) is True
            assert not task.done()  # drain completed while the passive watcher is still subscribed
        # An actual turn always pins drain, independent of the watcher subscription.
        runner._awaitable_work_count = lambda: 1
        assert restart_when_idle._idle(runner) is False
        runner._awaitable_work_count = lambda: 0
    finally:
        release.set()
        await asyncio.wait_for(task, timeout=5)
    assert runner._live_process_watchers == set()
    assert runner._turn_process_watchers == set()
    assert restart_when_idle._idle(runner) is True


@pytest.mark.asyncio
@pytest.mark.parametrize("outcome", ["refused", "cancelled", "failed"])
async def test_future_turn_reservation_is_released_on_every_watcher_exit(monkeypatch, outcome):
    entered = asyncio.Event()

    @asynccontextmanager
    async def scope():
        yield

    async def resolve_scope(*args):
        return None if outcome == "refused" else scope()

    async def watch(watcher):
        entered.set()
        if outcome == "failed":
            raise ValueError("watch failed")
        await asyncio.Event().wait()

    runner = SimpleNamespace(_watch_process=watch)
    monkeypatch.setattr(run_notifications, "completion_event_scope_or_refuse", resolve_scope)
    task = asyncio.create_task(run_notifications.GatewayNotificationsMixin._run_process_watcher(
        runner, {"session_id": "future-turn", "notify_on_complete": True}))
    if outcome == "cancelled":
        await asyncio.wait_for(entered.wait(), timeout=5)
        task.cancel()
    if outcome == "refused":
        await asyncio.wait_for(task, timeout=5)
    else:
        with pytest.raises(asyncio.CancelledError if outcome == "cancelled" else ValueError):
            await asyncio.wait_for(task, timeout=5)
    assert runner._live_process_watchers == set()
    assert runner._turn_process_watchers == set()
