"""Parked snapshots age on persisted timers, not source writes. [daveey]"""
from copy import deepcopy
import math

import pytest

from hermes_cli import kanban_db as kb
from hermes_session_state_collect import collect


def differences(a, b, path=''):
    if isinstance(a, dict) and isinstance(b, dict):
        return [d for k in a.keys() | b.keys() if k not in ('computed_at', 'rev')
                for d in differences(a.get(k), b.get(k), path + '/' + k)]
    if isinstance(a, list) and isinstance(b, list) and len(a) == len(b):
        return [d for i, (x, y) in enumerate(zip(a, b)) for d in differences(x, y, path + '/' + str(i))]
    return [] if a == b else [(path, a, b)]


@pytest.mark.parametrize('kind', ['ci', 'deploy'])
@pytest.mark.parametrize('linked', [True, False])
@pytest.mark.parametrize('legacy_gap', [False, True])
def test_parked_delivery_read_boundaries(db, board, store, clock, monkeypatch, kind, linked, legacy_gap):
    task = kb.create_task(board, title='Delivery', assignee='worker', session_id='chat' if linked else None)
    if not linked:
        kb.create_task(board, title='Dependent', assignee='worker', parents=[task], session_id='chat')
    assert kb.schedule_task(board, task, reason='Waiting for delivery', wake_check='false',
                            awaiting={'kind': kind, 'ref': 'https://example.test/runs/1'})
    clock.now += 2  # Creation uses the real wall clock; begin after its integer timestamp.
    inputs = collect(db, 'chat')
    acquired = inputs['acquired_at']
    key = f'default/{task}'
    if legacy_gap:
        # Explicit old-adapter control: real current readers emit incomplete_wait_condition,
        # which correctly withdraws at 60s, not the legacy producer-gap 360s ceiling.
        for row in inputs['dependency_graph']['rows'].values():
            row['execution_observations'] = []
    monkeypatch.setattr(store, '_collect', lambda *a, **kw: deepcopy(inputs))
    before = store.recompute('chat')
    assert before['cards'][key]['view']['parked'] is True
    assert before['cards'][key]['blocked_on'] == kind
    assert before['next_change_at'] == math.nextafter(acquired + 60, math.inf)
    boundaries = (acquired + 60, acquired + 360) if legacy_gap else (acquired + 60,)
    for boundary in boundaries:
        previous = store.get('chat')
        for at in (math.nextafter(boundary, -math.inf), boundary):
            clock.now = at
            store.run_once()
            assert store.get('chat')['rev'] == previous['rev']
        clock.now = math.nextafter(boundary, math.inf)
        store.run_once()
        after = store.get('chat')
        assert after['rev'] > previous['rev']
        if legacy_gap:
            assert 'Historical board status' in str(after['cards'][key]['view']['details'])
        else:
            assert 'status unknown (incomplete wait condition)' in after['cards'][key]['detail']
        if legacy_gap and boundary == acquired + 60:
            assert after['cards'][key]['blocked_on'] == kind
            assert after['next_change_at'] == math.nextafter(acquired + 360, math.inf)
        else:
            assert after['cards'][key]['blocked_on'] == 'unknown'
            assert after['cards'][key]['view']['last_wait_kind'] == kind
            if legacy_gap:
                assert after['next_change_at'] is None
    if not legacy_gap:
        expiry = after['next_change_at']
        assert expiry is not None
        assert acquired + 60 < expiry < acquired + 360
        clock.now = math.nextafter(expiry, -math.inf)
        store.run_once()
        assert store.get('chat')['rev'] == after['rev']
        clock.now = expiry
        store.run_once()
        expired = store.get('chat')
        assert expired['rev'] > after['rev']
        assert 'source expired' in expired['cards'][key]['detail']
        assert expired['next_change_at'] is None
        after = expired
    for elapsed in (361, 400, 500):
        clock.now = acquired + elapsed
        later = store.recompute('chat')
        assert later['rev'] == after['rev'], differences(after, later)


@pytest.mark.parametrize('kind', ['ci', 'deploy'])
def test_real_recollection_renews_parked_read_without_semantic_revision(db, board, store, clock, kind):
    task = kb.create_task(board, title='Delivery', assignee='worker', session_id='chat')
    assert kb.schedule_task(board, task, reason='Waiting for delivery', wake_check='false',
                            awaiting={'kind': kind, 'ref': 'https://example.test/runs/1'})
    clock.now += 2
    before = store.recompute('chat')
    clock.now += 30
    after = store.recompute('chat')
    assert after['cards'] == before['cards']
    assert after['rev'] == before['rev']
    assert after['computed_at'] == before['computed_at']
    assert after['next_change_at'] > before['next_change_at']
    assert store.get('chat') == after
    assert len(store.pushed) == 1
    assert store.reconcile() == 0

    from hermes_session_state_store import SessionStateStore

    renewed_inputs = collect(db, 'chat')
    reopened = SessionStateStore(db, clock=clock, collect=lambda *a, **kw: deepcopy(renewed_inputs))
    try:
        assert reopened.get('chat')['next_change_at'] == after['next_change_at']
        clock.now = after['next_change_at']
        reopened.run_once()
        expired = reopened.get('chat')
        assert expired['rev'] > after['rev']
        assert expired['cards'][f'default/{task}']['blocked_on'] == 'unknown'
    finally:
        reopened.stop()
