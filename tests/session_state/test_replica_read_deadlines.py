"""Frozen acquisition cannot be renewed by pure reduction or a timer. [daveey]"""
from copy import deepcopy
import math
import sqlite3

import pytest

from hermes_session_state_collect import collect
from tests.session_state import test_session_state_replica_closure as fixtures

replica = fixtures.replica


@pytest.mark.parametrize('linked', [False, True])
def test_frozen_real_replica_read_expires_on_persisted_timer(db, store, replica, clock, monkeypatch, linked):
    if linked:
        with sqlite3.connect(replica) as conn:
            conn.execute("UPDATE tasks SET status='running' WHERE id='child'")
    inputs = collect(db, 'chat')
    acquired = inputs['acquired_at']
    clock.now = acquired
    key = 'remote/default/default/' + ('child' if linked else 'parent')
    monkeypatch.setattr(store, '_collect', lambda *a, **kw: deepcopy(inputs))
    before = store.recompute('chat')
    assert before['cards'][key]['view']['reported'] is True
    boundary = acquired + 60
    assert before['next_change_at'] == math.nextafter(boundary, math.inf)
    for now in (math.nextafter(boundary, -math.inf), boundary):
        clock.now = now
        store.run_once()
        assert store.get('chat')['rev'] == before['rev']
    clock.now = math.nextafter(boundary, math.inf)
    store.run_once()
    after = store.get('chat')
    assert after['rev'] > before['rev']
    assert after['cards'][key]['section'] == 'waiting'
    assert after['cards'][key]['view'].get('reported') is not True
    assert after['cards'][key]['blocked_on'] == 'unknown'


def test_reported_sync_ceiling_is_independent_of_read_renewal(db, store, replica, clock, monkeypatch):
    inputs = collect(db, 'chat')
    key = 'remote/default/default/parent'
    synced = inputs['dependency_graph']['rows'][key]['synced_at']
    # Explicit adapter control: normal Board source expiry is earlier. This
    # longer authority tests the independent panel ceiling without weakening it.
    for row in inputs['dependency_graph']['rows'].values():
        row['source_expires_at'] = synced + 1000
    inputs['acquired_at'] = synced + 250
    clock.now = synced + 250
    monkeypatch.setattr(store, '_collect', lambda *a, **kw: deepcopy(inputs))
    before = store.recompute('chat')
    assert before['cards'][key]['view']['reported'] is True
    boundary = synced + 300
    assert before['next_change_at'] == math.nextafter(boundary, math.inf)
    clock.now = boundary
    store.run_once()
    assert store.get('chat')['rev'] == before['rev']
    clock.now = math.nextafter(boundary, math.inf)
    store.run_once()
    after = store.get('chat')
    assert after['cards'][key]['section'] == 'waiting'
    assert after['cards'][key]['view'].get('reported') is not True
    assert after['rev'] > before['rev']


def test_actual_recollection_renews_read_not_replica_authority(db, store, replica, clock):
    from hermes_cli.kanban_session_activity import HUB_STALE_AFTER_S

    before = store.recompute('chat')
    key = 'remote/default/default/parent'
    first = collect(db, 'chat')
    clock.now = before['next_change_at']
    second = collect(db, 'chat')
    assert second['acquired_at'] > first['acquired_at']
    assert second['dependency_graph']['rows'][key]['synced_at'] == first['dependency_graph']['rows'][key]['synced_at']
    store.run_once()
    renewed = store.get('chat')
    assert renewed['cards'][key]['view']['reported'] is True
    assert renewed['next_change_at'] > clock.now
    clock.now = first['dependency_graph']['rows'][key]['synced_at'] + HUB_STALE_AFTER_S + 0.01
    store.run_once()
    expired = store.get('chat')
    assert expired['cards'][key]['blocked_on'] == 'unknown'
    assert expired['cards'][key]['view'].get('reported') is not True
