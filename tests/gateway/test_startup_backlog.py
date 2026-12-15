"""Backlog latency must not hold READY; existing owner tracking retains custody."""
import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from gateway import startup_backlog


@pytest.mark.asyncio
async def test_slow_backlog_runs_only_after_ready_and_is_owned(monkeypatch):
    authority = SimpleNamespace(profile_id='served')
    runner = SimpleNamespace(session_runtime_descriptor={'state': 'starting'}, _draining=False)
    monkeypatch.setattr('gateway.session_authorities.serving_authorities', lambda _: [authority])
    entered, release = asyncio.Event(), asyncio.Event()

    async def recover(runner_arg, owner):
        assert runner_arg is runner and owner is authority
        entered.set()
        await release.wait()

    monkeypatch.setattr(startup_backlog, 'recover_authority_sessions', recover)
    startup_backlog.start_backlog_recovery(runner)
    assert not entered.is_set()
    runner.session_runtime_descriptor['state'] = 'ready'
    startup_backlog.start_backlog_recovery(runner)
    await asyncio.wait_for(entered.wait(), 2)
    tasks = list(authority._mutation_tasks)
    assert len(tasks) == 1 and not tasks[0].done()
    assert runner.session_runtime_descriptor['state'] == 'ready'
    startup_backlog.start_backlog_recovery(runner)
    assert list(authority._mutation_tasks) == tasks
    release.set()
    await asyncio.gather(*tasks)
    await asyncio.sleep(0)
    assert not authority._mutation_tasks


@pytest.mark.asyncio
async def test_draining_gateway_does_not_start_backlog():
    runner = SimpleNamespace(session_runtime_descriptor={'state': 'ready'}, _draining=True)
    startup_backlog.start_backlog_recovery(runner)
    assert not getattr(runner, '_startup_backlog_started', False)


@pytest.mark.asyncio
async def test_retiring_authority_skips_recovery(monkeypatch):
    read = AsyncMock()
    monkeypatch.setattr('gateway.session_local_startup.recover_local_sessions_async', read)
    owner = SimpleNamespace(retiring=True, retired=False)
    assert await startup_backlog.recover_authority_sessions(SimpleNamespace(_draining=False), owner) == {}
    read.assert_not_awaited()


@pytest.mark.asyncio
async def test_background_failure_is_logged_not_replayed(monkeypatch, caplog):
    owner = SimpleNamespace(profile_id='served')
    runner = SimpleNamespace(session_runtime_descriptor={'state': 'ready'}, _draining=False)
    monkeypatch.setattr('gateway.session_authorities.serving_authorities', lambda _: [owner])
    recovery = AsyncMock(side_effect=RuntimeError('lost ACK'))
    monkeypatch.setattr(startup_backlog, 'recover_authority_sessions', recovery)
    startup_backlog.start_backlog_recovery(runner)
    await asyncio.gather(*owner._mutation_tasks)
    startup_backlog.start_backlog_recovery(runner)
    assert recovery.await_count == 1
    assert 'durable backlog retained' in caplog.text
