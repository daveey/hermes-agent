"""Startup consumes the real close-cleanup transport's retry-safety evidence."""
import asyncio
from types import SimpleNamespace

import pytest

from gateway import session_local_startup as startup
from gateway import session_viewer_close as closing
from persistence.core.errors import StoreUnavailable, TransientStoreError
from tests.persistence.aurora import test_runtime_finished_closes as helpers

cp = helpers.cp
owned_graph = helpers.owned_graph
isolated_cp = helpers.isolated_cp


def _owner(monkeypatch, cp):
    owner = SimpleNamespace(profile_id='fixture', epoch=1, sessions={}, pending_closes={},
                            retiring=False, retired=False, runner=SimpleNamespace(adapters={}, _draining=False))
    monkeypatch.setattr(closing, 'authority_persistence', lambda authority: SimpleNamespace(runtime=cp.runtime))

    async def no_adoption(*args, **kwargs):
        return None

    monkeypatch.setattr('gateway.session_local_adoption.adopt_local_compressions', no_adoption)
    monkeypatch.setattr(startup, '_prepare', lambda *args: ({}, {}, {}, {}, []))
    published = []
    monkeypatch.setattr(startup, '_publish', lambda *args: published.append(True) or True)
    return owner, published


def _clock(monkeypatch, sleep):
    monkeypatch.setattr(startup, 'asyncio', SimpleNamespace(**{**vars(asyncio), 'sleep': sleep}))


@pytest.mark.asyncio
@pytest.mark.parametrize('reply', [(0, None), (503, {'detail': {'reason': 'unavailable'}}),
                                 (409, {'detail': {'reason': 'storage_unavailable'}})])
async def test_startup_never_replays_cleanup_after_committed_but_lost_ack(cp, monkeypatch, caplog, reply):
    owner, published = _owner(monkeypatch, cp)
    cp.replace_reply = reply
    waits = []

    async def sleep(delay):
        waits.append(delay)

    _clock(monkeypatch, sleep)
    await startup.recover_local_sessions_async(owner, initial=True)
    assert cp.reads == cp.replaces == 1
    assert not published and not waits
    assert not getattr(owner, '_mutation_tasks', set())
    assert 'leaving uncertain work for later reconciliation' in caplog.text
    assert len(cp.snapshot['authority']['receipts']) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize('reply', [(0, None), (503, {'detail': {'reason': 'unavailable'}}),
                                 (409, {'detail': {'reason': 'storage_unavailable'}})])
async def test_startup_retries_proven_read_failures_through_actual_cp_cleanup(cp, monkeypatch, reply):
    owner, published = _owner(monkeypatch, cp)
    cp.read_reply = reply
    waits = []

    async def sleep(delay):
        waits.append(delay)
        assert cp.replaces == 0 and not published
        cp.read_reply = None

    _clock(monkeypatch, sleep)
    await startup.recover_local_sessions_async(owner, initial=True)
    assert cp.reads == 2 and cp.replaces == 1
    assert published == [True] and waits == [.5]


@pytest.mark.parametrize('error', [StoreUnavailable, TransientStoreError, TimeoutError])
def test_legacy_session_list_timeout_is_safe_only_before_cleanup_starts(cp, monkeypatch, error):
    from persistence.aurora._runtime import _SessionRuntime
    runtime = _SessionRuntime(cp.ctx)
    monkeypatch.setattr(runtime, '_check_epoch', lambda epoch: None)

    def timeout():
        raise error('GET /v1/sessions timed out')

    monkeypatch.setattr(runtime, 'viewer_closes', timeout)
    with pytest.raises(error) as caught:
        runtime.forget_finished_viewer_closes(1)
    assert getattr(caught.value, 'coordination_retry_safe', False) is True
    assert cp.replaces == 0
