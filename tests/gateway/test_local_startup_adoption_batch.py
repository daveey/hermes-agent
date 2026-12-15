"""Startup batches read-only catch-up checks, never the fenced adoption writes."""
import asyncio
from contextvars import ContextVar
import threading
from types import SimpleNamespace

import pytest


@pytest.mark.asyncio
async def test_startup_due_reads_overlap_but_adoption_stays_ordered(monkeypatch):
    from gateway import session_local_adoption as adoption

    authority = SimpleNamespace()
    marker = ContextVar('local_adoption_fixture', default='missing')
    token = marker.set('owner')
    barrier = threading.Barrier(2)
    loop_thread = threading.get_ident()
    writes = []
    monkeypatch.setattr('gateway.session_local_recovery.local_receipt_ids', lambda authority: ['a', 'b'])

    def due(owner, sid):
        assert owner is authority
        assert marker.get() == 'owner'
        assert threading.get_ident() != loop_thread
        barrier.wait(timeout=5)
        return {'session_id': sid}

    def adopt(owner, sid, receipt):
        assert owner is authority and receipt == {'session_id': sid}
        assert threading.get_ident() != loop_thread
        writes.append(sid)

    monkeypatch.setattr(adoption, '_due', due)
    monkeypatch.setattr(adoption, '_adopt', adopt)
    try:
        await asyncio.wait_for(adoption.adopt_local_compressions(authority), 10)
    finally:
        marker.reset(token)
    assert writes == ['a', 'b']


@pytest.mark.asyncio
async def test_startup_skips_refused_receipt_without_skipping_healthy_peer(monkeypatch):
    from gateway import session_local_adoption as adoption
    from persistence.core.errors import AuthorityRefusal

    writes = []
    monkeypatch.setattr('gateway.session_local_recovery.local_receipt_ids',
                        lambda authority: ['unknown', 'healthy'])

    def due(authority, sid):
        if sid == 'unknown':
            raise AuthorityRefusal('unknown_execution')
        return {'session_id': sid}

    monkeypatch.setattr(adoption, '_due', due)
    monkeypatch.setattr(adoption, '_adopt', lambda authority, sid, receipt: writes.append(sid))
    await adoption.adopt_local_compressions(SimpleNamespace())
    assert writes == ['healthy']


@pytest.mark.asyncio
async def test_startup_does_not_hide_other_authority_refusals(monkeypatch):
    from gateway import session_local_adoption as adoption
    from persistence.core.errors import AuthorityRefusal

    monkeypatch.setattr('gateway.session_local_recovery.local_receipt_ids', lambda authority: ['stale'])

    def due(authority, sid):
        raise AuthorityRefusal('stale_epoch')

    monkeypatch.setattr(adoption, '_due', due)
    with pytest.raises(AuthorityRefusal, match='stale_epoch'):
        await adoption.adopt_local_compressions(SimpleNamespace())


@pytest.mark.asyncio
async def test_startup_does_not_hide_unexpected_preparation_failure(monkeypatch):
    from gateway import session_local_adoption as adoption

    monkeypatch.setattr('gateway.session_local_recovery.local_receipt_ids', lambda authority: ['broken'])

    def due(authority, sid):
        raise RuntimeError('unexpected preparation failure')

    monkeypatch.setattr(adoption, '_due', due)
    with pytest.raises(RuntimeError, match='unexpected preparation failure'):
        await adoption.adopt_local_compressions(SimpleNamespace())
