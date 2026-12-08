"""A temporarily unavailable close scan must not take down gateway startup."""
import asyncio
from types import SimpleNamespace

import pytest

from gateway import session_local_startup as startup
from gateway import session_viewer_close as closing
from persistence.core.errors import AuthorityRefusal, StoreUnavailable, TransientStoreError
from tests.gateway.test_local_session_orphan_end import _create, _owner


def _read_error(error, message):
    exc = error(message)
    exc.coordination_retry_safe = True
    return exc


def _clock(monkeypatch, sleep):
    # Do not replace asyncio.sleep process-wide: other owner workers still use asyncio.
    monkeypatch.setattr(startup, 'asyncio', SimpleNamespace(**{**vars(asyncio), 'sleep': sleep}))


@pytest.mark.asyncio
@pytest.mark.parametrize('error', [StoreUnavailable, TransientStoreError, TimeoutError])
@pytest.mark.parametrize('initial', [False, True])
async def test_close_scan_transient_failure_retries_without_publishing_partial_recovery(tmp_path, monkeypatch, error, initial):
    authority, _ = await _owner(tmp_path, monkeypatch)
    sid = _create(authority).session_id
    authority.sessions.clear()
    original, calls, waits = closing.forget_finished_closes, [], []

    def flaky(owner):
        calls.append(owner)
        if len(calls) == 1:
            raise _read_error(error, 'CP close scan timed out')
        return original(owner)

    async def sleep(delay):
        assert sid not in authority.sessions
        waits.append(delay)

    monkeypatch.setattr(closing, 'forget_finished_closes', flaky)
    _clock(monkeypatch, sleep)
    await startup.recover_local_sessions_async(authority, initial=initial)
    assert len(calls) == 2 and waits == [.5]
    assert sid in authority.sessions


@pytest.mark.asyncio
async def test_gateway_authority_construction_survives_close_scan_outage(tmp_path, monkeypatch):
    calls, waits = [], []
    original = closing.forget_finished_closes

    def flaky(owner):
        calls.append(owner)
        if len(calls) == 1:
            raise _read_error(StoreUnavailable, 'GET /v1/sessions timed out')
        return original(owner)

    async def sleep(delay):
        waits.append(delay)

    monkeypatch.setattr(closing, 'forget_finished_closes', flaky)
    _clock(monkeypatch, sleep)
    authority, _ = await _owner(tmp_path, monkeypatch)
    assert authority is not None and len(calls) == 2 and waits == [.5]


@pytest.mark.asyncio
@pytest.mark.parametrize('recover', [True, False])
async def test_exhausted_startup_defers_one_tracked_pass_with_a_finite_retry_budget(tmp_path, monkeypatch, caplog, recover):
    authority, _ = await _owner(tmp_path, monkeypatch)
    sid = _create(authority).session_id
    authority.sessions.clear()
    original, calls, waits = closing.forget_finished_closes, [], []
    deferred_entered, release = asyncio.Event(), asyncio.Event()

    def unavailable(owner):
        calls.append(owner)
        if len(calls) <= 4 or not recover:
            raise _read_error(StoreUnavailable, 'CP unavailable')
        return original(owner)

    async def sleep(delay):
        waits.append(delay)
        if delay == 30:
            deferred_entered.set()
            await release.wait()

    monkeypatch.setattr(closing, 'forget_finished_closes', unavailable)
    _clock(monkeypatch, sleep)
    await startup.recover_local_sessions_async(authority)
    await asyncio.wait_for(deferred_entered.wait(), 5)
    assert waits == [.5, 2, 5, 30] and len(calls) == 4
    assert sid not in authority.sessions
    tasks = list(getattr(authority, '_mutation_tasks', ()))
    assert len(tasks) == 1 and not tasks[0].done()
    try:
        release.set()
        await asyncio.wait_for(asyncio.gather(*tasks), 5)
        assert (sid in authority.sessions) is recover
        assert len(calls) == (5 if recover else 8)
        assert waits == ([.5, 2, 5, 30] if recover else [.5, 2, 5, 30, .5, 2, 5])
        assert 'deferring one recovery pass' in caplog.text
    finally:
        release.set()
        await asyncio.gather(*tasks, return_exceptions=True)


@pytest.mark.asyncio
async def test_retirement_during_backoff_does_not_restart_storage_work(tmp_path, monkeypatch):
    authority, _ = await _owner(tmp_path, monkeypatch)
    calls = []

    def unavailable(owner):
        calls.append(owner)
        raise _read_error(TimeoutError, 'CP timed out')

    async def sleep(delay):
        authority.retiring = True

    monkeypatch.setattr(closing, 'forget_finished_closes', unavailable)
    _clock(monkeypatch, sleep)
    await startup.recover_local_sessions_async(authority)
    assert len(calls) == 1
    assert not getattr(authority, '_mutation_tasks', set())


@pytest.mark.asyncio
async def test_cancellation_during_retry_is_not_swallowed(tmp_path, monkeypatch):
    authority, _ = await _owner(tmp_path, monkeypatch)

    def unavailable(owner):
        raise _read_error(StoreUnavailable, 'CP unavailable')

    async def sleep(delay):
        raise asyncio.CancelledError

    monkeypatch.setattr(closing, 'forget_finished_closes', unavailable)
    _clock(monkeypatch, sleep)
    with pytest.raises(asyncio.CancelledError):
        await startup.recover_local_sessions_async(authority)
    assert not getattr(authority, '_mutation_tasks', set())


@pytest.mark.asyncio
async def test_nontransient_preparation_errors_still_escape(tmp_path, monkeypatch):
    authority, _ = await _owner(tmp_path, monkeypatch)

    def broken(owner):
        raise ValueError('invalid receipt')

    monkeypatch.setattr(closing, 'forget_finished_closes', broken)
    with pytest.raises(ValueError, match='invalid receipt'):
        await startup.recover_local_sessions_async(authority)


@pytest.mark.parametrize('reason', ['storage_unavailable', 'owner_mismatch'])
def test_finished_close_refusal_only_translates_unavailability(monkeypatch, reason):
    def refused(epoch):
        raise AuthorityRefusal(reason)

    monkeypatch.setattr(closing, 'authority_persistence', lambda owner: SimpleNamespace(
        runtime=SimpleNamespace(forget_finished_viewer_closes=refused)))
    owner = SimpleNamespace(epoch=7)
    if reason == 'storage_unavailable':
        with pytest.raises(StoreUnavailable) as caught:
            closing.forget_finished_closes(owner)
        assert isinstance(caught.value.__cause__, AuthorityRefusal)
    else:
        assert closing.forget_finished_closes(owner) == 0
