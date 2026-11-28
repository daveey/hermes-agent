"""Canonical runtime collection reaches the same persisted presentation as cards. [daveey]"""
import subprocess
import sys
import time

import pytest

from hermes_session_state_collect import collect
from hermes_session_state_reducer import reduce
from tools.process_registry import ProcessRegistry, ProcessSession


def _rows(state, kind, section):
    return [r for r in state.to_dict()['sections'][section] if r['kind'] == kind]


def test_persisted_child_birth_expiry_exit(db, store, clock):
    now = time.time()
    db.create_session('child', source='subagent', parent_session_id='chat')
    db._write_rowcount("UPDATE sessions SET title='Inspect source',started_at=?,last_activity_at=? WHERE id='child'", (now - 5, now))
    inputs = collect(db, 'chat')
    state = reduce(inputs, now=now)
    assert [r['title'] for r in _rows(state, 'subagent', 'running')] == ['Inspect source']
    assert state.next_change_at == now + 180
    late = reduce(inputs, now=now + 181)
    assert not _rows(late, 'subagent', 'running')
    row = _rows(late, 'subagent', 'waiting')[0]
    assert row['last_wait_kind'] == 'agent'
    assert late.session.mode != 'running'
    clock.now = time.time()
    before = store.recompute('chat')
    assert before['next_change_at'] is not None, before
    clock.now = before['next_change_at']
    store.run_once()
    after = store.get('chat')
    assert after['rev'] > before['rev']
    assert not [r for r in after['sections']['running'] if r['kind'] == 'subagent']
    assert after['session']['mode'] != 'running'
    db._write_rowcount("UPDATE sessions SET ended_at=?,end_reason='completed' WHERE id='child'", (now + 2,))
    assert not _rows(reduce(collect(db, 'chat'), now=now + 3), 'subagent', 'running')


def test_real_process_birth_exit_and_unknown_identity(db, store, registry, monkeypatch):
    from hermes_cli import process_session_activity as psa, kanban_execution_observations as keo

    psa._reset_cache_for_tests()
    monkeypatch.setattr(keo, 'local_scope', lambda: ('local', 'default'))
    proc = subprocess.Popen([sys.executable, '-c', 'import sys; sys.stdin.read()'], stdin=subprocess.PIPE)
    try:
        entry = ProcessSession(id='proc_owned', command='inspect source', task_id='default', session_key='chat',
                               parent_session_id='chat', pid=proc.pid,
                               host_start_time=ProcessRegistry._safe_host_start_time(proc.pid), started_at=time.time())
        registry._running[entry.id] = entry
        inputs = collect(db, 'chat')
        state = reduce(inputs, now=time.time())
        rows = _rows(state, 'process', 'running')
        assert len(rows) == 1 and rows[0]['title'] == 'inspect source', (inputs['runtime'], state.to_dict())
        assert rows[0]['actions'][-1]['target']['id'] == entry.id
        assert state.next_change_at is not None
        persisted = store.recompute('chat')
        assert persisted['next_change_at'] is not None, persisted
        entry.exited = True
        entry.exit_code = 1
        entry.exited_at = time.time()
        registry._finished[entry.id] = registry._running.pop(entry.id)
        failed = reduce(collect(db, 'chat'), now=time.time())
        assert not _rows(failed, 'process', 'running')
        assert _rows(failed, 'process', 'stuck')[0]['detail'] == 'failed'

        monkeypatch.setattr(registry, 'is_completion_consumed', lambda wid: wid == entry.id)
        handled = reduce(collect(db, 'chat'), now=time.time())
        assert not any(r['kind'] == 'process' for rows in handled.sections.values() for r in rows)
    finally:
        proc.communicate(timeout=10)


@pytest.mark.parametrize('foreign', [True, False])
def test_child_identity_and_stale_clock(db, store, foreign):
    now = time.time()
    db.create_session('other', source='desktop')
    db.create_session('child', source='subagent', parent_session_id='other' if foreign else 'chat')
    db._write_rowcount("UPDATE sessions SET started_at=?,last_activity_at=? WHERE id='child'", (now - 400, now - 300))
    state = reduce(collect(db, 'chat'), now=now)
    assert not _rows(state, 'subagent', 'running')
    assert bool(_rows(state, 'subagent', 'waiting')) is not foreign


def test_child_inventory_failure_is_unknown_and_recovers(db, store, monkeypatch):
    original = db._read_all

    def read(sql, args=()):
        if sql.startswith('SELECT id,title,parent_session_id'):
            raise OSError('unavailable inventory')
        return original(sql, args)

    with monkeypatch.context() as scoped:
        scoped.setattr(db, '_read_all', read)
        unknown = store.recompute('chat')
    assert unknown['sources']['runtime:subagent']['coverage'] == 'unknown'
    assert unknown['header']['status'] == 'unknown'
    recovered = store.recompute('chat')
    assert 'runtime:subagent' not in recovered['sources']


def test_unprobed_registry_process_is_not_running(db, store, registry):
    entry = ProcessSession(id='proc_unprobed', command='inspect', task_id='default', parent_session_id='chat')
    registry._running[entry.id] = entry
    state = reduce(collect(db, 'chat'), now=time.time())
    assert not _rows(state, 'process', 'running')
    assert _rows(state, 'process', 'waiting')[0]['evidence_state'] == 'unknown'
    assert state.session.mode != 'running'


@pytest.mark.parametrize('ahead', [1, 120, 121])
def test_acquisition_skew_and_deadline_agree(db, store, ahead):
    now = time.time()
    db.create_session('child', source='subagent', parent_session_id='chat')
    db._write_rowcount("UPDATE sessions SET started_at=?,last_activity_at=? WHERE id='child'", (now - 5, now))
    inputs = collect(db, 'chat')
    state = reduce(inputs, now=now - ahead)
    assert bool(_rows(state, 'subagent', 'running')) is (ahead <= 120)
    assert (state.next_change_at is not None) is (ahead <= 120)
