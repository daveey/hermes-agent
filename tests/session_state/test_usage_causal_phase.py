"""Assembled phase must preserve causal evidence after nullable accounting UID migration. [daveey]"""
import json
import sqlite3
import time

import pytest

from hermes_cli import kanban_db as kb, kanban_execution_source as source


def _phase(conn, tid):
    with source.transaction(conn):
        captured = source.assemble(conn, [tid], board='default', gateway='fixture', profile='default', observed_at=time.time())[tid]
    return captured, source._phase_raw({'id': tid}, captured)


@pytest.mark.parametrize('evidence', ['causal', 'null', 'list', 'malformed', 'state', 'event_uid', 'empty_event_uid', 'run_uid'])
def test_retained_sync_evidence_never_becomes_local_phase(board, evidence):
    tid = kb.create_task(board, title='retained causal history', assignee='default')
    value = {'status': 'blocked'}
    if evidence == 'causal':
        value['_recovery_history_v1'] = {'identity': 'foreign-event', 'predecessors': ['missing-parent']}
    elif evidence in ('null', 'list'):
        value['_recovery_history_v1'] = None if evidence == 'null' else []
    payload = '{"_recovery_history_v1":' if evidence == 'malformed' else json.dumps(value)
    with kb.write_txn(board):
        board.execute("UPDATE tasks SET status='blocked' WHERE id=?", (tid,))
        board.execute("UPDATE task_events SET kind='blocked',payload=? WHERE task_id=? AND kind='created'", (payload, tid))
        if evidence == 'state':
            board.execute('CREATE TABLE kanban_sync_state (id INTEGER)')
        elif evidence in ('event_uid', 'empty_event_uid'):
            board.execute('UPDATE task_events SET uid=? WHERE task_id=?', ('foreign-event' if evidence == 'event_uid' else '', tid))
        elif evidence == 'run_uid':
            board.execute('ALTER TABLE task_runs ADD COLUMN uid TEXT')
    captured, phase = _phase(board, tid)
    assert captured['synced'] is True
    assert phase['state'] == 'unknown'
    assert phase['source_revision'] is None


@pytest.mark.parametrize('marker', [{'identity': 'foreign', 'predecessors': ['missing']}, None, []])
def test_copied_history_without_event_uid_column_is_still_synced(marker):
    # A deliberately minimal historical read schema, not a writer or migration fixture.
    with sqlite3.connect(':memory:') as conn:
        conn.execute('CREATE TABLE tasks (id TEXT, status TEXT)')
        conn.execute('CREATE TABLE task_events (id INTEGER, task_id TEXT, kind TEXT, payload TEXT, created_at INTEGER)')
        conn.execute("INSERT INTO tasks VALUES('t','blocked')")
        conn.execute("INSERT INTO task_events VALUES(1,'t','blocked',?,1)",
                     (json.dumps({'status': 'blocked', '_recovery_history_v1': marker}),))
        captured, phase = _phase(conn, 't')
        assert captured['synced'] is True
        assert phase['state'] == 'unknown'


@pytest.mark.parametrize('mode', ['empty', None, 'primary', 'replica', 'invalid', 'off', 'shadow'])
def test_sync_state_mode_preserves_retained_unknown_and_local_authority(board, mode):
    tid = kb.create_task(board, title='mode evidence', assignee='default')
    with kb.write_txn(board):
        board.execute('CREATE TABLE kanban_sync_state (mode TEXT)')
        if mode != 'empty':
            board.execute('INSERT INTO kanban_sync_state VALUES (?)', (mode,))
    captured, phase = _phase(board, tid)
    assert captured['synced'] is (mode not in ('off', 'shadow'))
    assert phase['state'] == ('queued' if mode in ('off', 'shadow') else 'unknown')


def test_ordinary_local_claim_with_projected_null_uid_stays_running(board):
    tid = kb.create_task(board, title='healthy local claim', assignee='default')
    run = kb.claim_task(board, tid)
    assert run is not None
    captured, phase = _phase(board, tid)
    assert captured['synced'] is False
    assert 'uid' in captured['current_run'] and captured['current_run']['uid'] is None
    assert phase['state'] == 'running'
    assert phase['identity']['run_id'] == captured['current_run']['id']
    assert phase['generation_portable'] is False
