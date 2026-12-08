"""The initial boot-receipt scan has the same bounded startup retry contract."""
import asyncio
from types import SimpleNamespace

import pytest

from gateway import session_local_startup as startup
from persistence.core.errors import AuthorityRefusal, StoreUnavailable, TransientStoreError
from tests.persistence.aurora import test_binding_boot_physical as helpers

cp = helpers.cp
owned_graph = helpers.owned_graph
isolated_cp = helpers.isolated_cp


def _owner(monkeypatch, cp):
    owner = SimpleNamespace(profile_id='fixture', epoch=1, sessions={}, pending_closes={},
                            retiring=False, retired=False, runner=SimpleNamespace(adapters={}, _draining=False))
    # Keep real adoption's initial receipt lookup and the real CP binding/HTTP read.
    cp.boot['receipts'] = []
    monkeypatch.setattr('gateway.session_local_recovery.local_receipt_ids',
                        lambda authority: cp.bindings.boot_session_ids())
    monkeypatch.setattr('gateway.session_viewer_close.forget_finished_closes', lambda authority: 0)
    monkeypatch.setattr(startup, '_prepare', lambda *args: ({}, {}, {}, {}, []))
    published = []
    monkeypatch.setattr(startup, '_publish', lambda *args: published.append(True) or True)
    return owner, published


@pytest.mark.asyncio
@pytest.mark.parametrize('reply', [(0, None), (503, {'detail': {'reason': 'unavailable'}}),
                                 (409, {'detail': {'reason': 'storage_unavailable'}}),
                                 (409, {'detail': {'reason': 'revision_conflict'}})])
async def test_initial_boot_read_retries_before_adoption_or_publication(cp, monkeypatch, reply):
    owner, published = _owner(monkeypatch, cp)
    cp.read_reply = reply
    waits = []

    async def sleep(delay):
        assert cp.replaces == 0 and not published
        waits.append(delay)
        cp.read_reply = None

    monkeypatch.setattr(startup, 'asyncio', SimpleNamespace(**{**vars(asyncio), 'sleep': sleep}))
    await startup.recover_local_sessions_async(owner, initial=True)
    assert cp.reads == 2 and cp.replaces == 0
    assert waits == [.5] and published == [True]


@pytest.mark.asyncio
@pytest.mark.parametrize('reason', ['owner_mismatch', 'stale_epoch', 'permission_denied'])
async def test_initial_boot_read_nontransient_refusals_escape(cp, monkeypatch, reason):
    owner, published = _owner(monkeypatch, cp)
    cp.read_reply = 409, {'detail': {'reason': reason}}
    with pytest.raises(AuthorityRefusal):
        await startup.recover_local_sessions_async(owner, initial=True)
    assert cp.reads == 1 and cp.replaces == 0 and not published


@pytest.mark.asyncio
@pytest.mark.parametrize('error', [StoreUnavailable, TransientStoreError, TimeoutError])
async def test_boot_transport_timeout_is_retryable(cp, monkeypatch, error):
    owner, published = _owner(monkeypatch, cp)
    original, calls, waits = cp.remote.transport.request, [], []

    def request(method, path, **kwargs):
        calls.append(path)
        if len(calls) == 1:
            raise error('boot read timeout')
        return original(method, path, **kwargs)

    async def sleep(delay):
        waits.append(delay)

    monkeypatch.setattr(cp.remote.transport, 'request', request)
    monkeypatch.setattr(startup, 'asyncio', SimpleNamespace(**{**vars(asyncio), 'sleep': sleep}))
    await startup.recover_local_sessions_async(owner, initial=True)
    assert len(calls) == 2 and cp.replaces == 0
    assert waits == [.5] and published == [True]


@pytest.mark.asyncio
@pytest.mark.parametrize('reason', ['storage_unavailable', 'revision_conflict'])
async def test_unproven_transient_authority_outcome_is_not_replayed(cp, monkeypatch, reason):
    owner, published = _owner(monkeypatch, cp)
    calls = []

    def uncertain(authority):
        calls.append(True)
        raise AuthorityRefusal(reason)

    monkeypatch.setattr('gateway.session_viewer_close.forget_finished_closes', uncertain)
    await startup.recover_local_sessions_async(owner, initial=True)
    assert cp.reads == 1 and cp.replaces == 0 and calls == [True]
    assert not published and not getattr(owner, '_mutation_tasks', set())
