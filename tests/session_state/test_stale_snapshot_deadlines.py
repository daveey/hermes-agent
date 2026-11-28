"""Stale snapshot wording changes only at semantic boundaries. [daveey]"""
import pytest

from tests.session_state.test_semantic_deadlines import fixed_inputs


@pytest.mark.parametrize('linked', [True, False])
def test_stale_snapshot_history_boundary_without_source_write(db, board, store, clock, monkeypatch, linked):
    synced = clock.now - 10
    _inputs, row, key = fixed_inputs(db, board, store, monkeypatch, status='scheduled',
                                  remote=True, stale=True, synced_at=synced)
    row['linked'] = linked
    first = store.recompute('chat')
    assert first['next_change_at'] == synced + 301
    assert 'clock_text' in first['cards'][key]['view']
    for age in (11, 300):
        clock.now = synced + age
        assert store.recompute('chat')['rev'] == first['rev']
    clock.now = synced + 301
    store.run_once()
    historical = store.get('chat')
    assert historical['rev'] > first['rev']
    assert any('Historical board status' in s for s in historical['cards'][key]['view']['details'])
    assert historical['next_change_at'] is None
    for age in (359, 360, 400):
        clock.now = synced + age
        assert store.recompute('chat')['rev'] == historical['rev']
