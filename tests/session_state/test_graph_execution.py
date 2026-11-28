"""Closure-only executors use current-run evidence, never replica pull time. [daveey]"""
import sqlite3

import pytest

from hermes_cli import kanban_db as kb
from hermes_session_state_collect import collect
from hermes_session_state_reducer import reduce
from tests.session_state import test_session_state_replica_closure as helpers

replica = helpers.replica


def test_local_closure_reads_actual_current_attempt(db, board, clock, monkeypatch):
    import hermes_constants
    from pathlib import Path

    monkeypatch.setattr(hermes_constants, 'get_default_hermes_root', lambda *, home=None: Path(db.db_path).parent)
    parent = kb.create_task(board, title='Build', assignee='worker')
    assert kb.claim_task(board, parent) is not None
    with kb.write_txn(board):
        board.execute('UPDATE task_runs SET last_heartbeat_at=? WHERE task_id=?', (clock.now, parent))
    child = kb.create_task(board, title='Ship', assignee='worker', parents=[parent], session_id='chat')
    inputs = collect(db, 'chat')
    row = inputs['dependency_graph']['rows'][f'default/{parent}']
    assert row['linked'] is False
    obs = row['execution_observations'][0]
    assert obs['identity']['work_id'] == parent
    assert obs['identity']['profile'] == 'default'
    assert obs['state'] == 'running', obs
    now = max(clock.now, obs['observed_at'])
    state = reduce(inputs, now=now)
    assert state.cards[f'default/{parent}'].section == 'running'
    assert state.cards[f'default/{child}'].section == 'waiting'
    assert parent in str(state.cards[f'default/{child}'].view['actions'])


def test_store_wakes_at_executor_expiry_without_a_source_write(store, replica, clock):
    seed_running_parent(replica, clock.now)
    before = store.recompute('chat')
    parent = 'remote/default/default/parent'
    assert before['cards'][parent]['section'] == 'running'
    inputs = collect(store.db, 'chat')
    expiry = inputs['dependency_graph']['rows'][parent]['execution_observations'][0]['valid_until']
    assert before['next_change_at'] <= expiry
    clock.now = expiry
    store.run_once()
    after = store.get('chat')
    assert after['rev'] > before['rev']
    assert after['cards'][parent]['section'] != 'running'
    assert after['cards'][parent]['source']['freshness'] == 'live'


def seed_running_parent(path, now):
    with sqlite3.connect(path) as conn:
        conn.executescript(
            'ALTER TABLE tasks ADD COLUMN current_run_id INTEGER;'
            'ALTER TABLE task_events ADD COLUMN run_id INTEGER;'
            'ALTER TABLE task_events ADD COLUMN uid TEXT;'
            'CREATE TABLE task_runs (id INTEGER PRIMARY KEY, task_id TEXT, uid TEXT, status TEXT, ended_at REAL);')
        conn.execute("UPDATE tasks SET current_run_id=7 WHERE id='parent'")
        conn.execute("INSERT INTO task_runs VALUES (7,'parent','run-parent','running',NULL)")
        conn.execute("INSERT INTO task_events(task_id,kind,payload,created_at,run_id,uid) "
                     "VALUES ('parent','heartbeat','{}',?,7,'beat-parent')", (now - 10,))


def test_closure_executor_observation_and_expiry(db, replica, clock):
    seed_running_parent(replica, clock.now)
    inputs = collect(db, 'chat')
    parent = inputs['dependency_graph']['rows']['remote/default/default/parent']
    obs = parent['execution_observations'][0]
    assert obs['identity'] == {'gateway': 'remote', 'profile': 'default', 'board': 'default',
                               'kind': 'card', 'work_id': 'parent', 'run_id': 'run-parent'}
    assert obs['source'] == 'kanban.replica_run'
    assert obs['observed_at'] == pytest.approx(clock.now - 10, abs=0.00001, rel=0)
    assert obs['state'] == 'running'
    before = reduce(inputs, now=clock.now)
    assert before.cards['remote/default/default/parent'].section == 'running'
    assert before.next_change_at < obs['valid_until']  # Parked child read expires first.
    intermediate = reduce(inputs, now=before.next_change_at)
    assert intermediate.next_change_at == obs['valid_until']
    after = reduce(inputs, now=obs['valid_until'])
    assert after.cards['remote/default/default/parent'].section != 'running'


@pytest.mark.parametrize('change', [
    "UPDATE task_runs SET status='completed'",
    "UPDATE task_runs SET ended_at=1",
    "UPDATE task_runs SET task_id='foreign'",
    "UPDATE task_runs SET uid=NULL",
    "UPDATE task_events SET run_id=6",
    "UPDATE task_events SET uid=NULL",
])
def test_pull_and_old_or_mismatched_attempt_cannot_prove_running(db, replica, clock, change):
    seed_running_parent(replica, clock.now)
    with sqlite3.connect(replica) as conn:
        conn.execute(change)
    inputs = collect(db, 'chat')
    parent = inputs['dependency_graph']['rows']['remote/default/default/parent']
    observations = parent['execution_observations']
    assert observations and all(o['state'] != 'running' for o in observations)
    assert reduce(inputs, now=clock.now).cards['remote/default/default/parent'].section != 'running'
