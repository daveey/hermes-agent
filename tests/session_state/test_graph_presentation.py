"""Real board closure hydration preserves primary waits at intermediate nodes. [daveey]"""
from datetime import datetime, timezone, UTC
import json

import pytest

from hermes_cli import kanban_db as kb
from hermes_session_state_collect import collect
from hermes_session_state_panel_helpers import owned_card, wait_leaf
from hermes_session_state_panel_inputs import panel_bundle
from tests.session_state import test_session_state_replica_closure as replica_helpers

replica = replica_helpers.replica


@pytest.mark.parametrize('kind', ['clock', 'ci', 'deploy'])
def test_intermediate_primary_wait_survives_real_collection(db, board, clock, kind):
    grand = kb.create_task(board, title='Unrelated graph root', assignee='worker')
    parent = kb.create_task(board, title='Actual producer', assignee='worker', parents=[grand])
    child = kb.create_task(board, title='Linked child', assignee='worker', parents=[parent], session_id='chat')
    due = datetime.fromtimestamp(clock.now + 3600, UTC).isoformat()
    awaiting = {'kind': kind, 'why': 'Release window'}
    if kind != 'clock':
        awaiting['ref'] = 'https://example.com/jobs/42'
    assert kb.schedule_task(board, parent, reason=f'SCHEDULED_UNTIL={due} Release window',
                            clock_only=kind == 'clock', awaiting=awaiting,
                            wake_check='false' if kind != 'clock' else None)
    inputs = collect(db, 'chat')
    graph = inputs['dependency_graph']
    p = graph['rows'][f'default/{parent}']
    assert p['wait']['wait_kind'] == kind
    assert p['events'][-1]['kind'] == 'scheduled'
    assert json.loads(p['events'][-1]['payload'])['awaiting']['kind'] == kind
    bundle = panel_bundle(inputs, now=clock.now)
    root = next(r for r in bundle['tasks'] if r['id'] == child)
    detail = owned_card(root, bundle)['detail']
    leaf = wait_leaf(detail['qualified_parents'][0], bundle)
    assert leaf['id'] == parent
    assert leaf['wait']['wait_kind'] == kind
    assert not graph['errors']


def test_shadow_intermediate_wait_uses_its_own_history(db, board, replica, clock):
    import sqlite3

    local = kb.create_task(board, title='Real event producer', assignee='worker')
    due = datetime.fromtimestamp(clock.now + 3600, UTC).isoformat()
    assert kb.schedule_task(board, local, reason=f'SCHEDULED_UNTIL={due} Release window',
                            clock_only=True, awaiting={'kind': 'clock', 'why': 'Release window'})
    event = board.execute('SELECT kind,payload,created_at FROM task_events WHERE task_id=? AND kind=?',
                          (local, 'scheduled')).fetchone()
    with sqlite3.connect(replica) as conn:
        conn.execute("UPDATE tasks SET status='scheduled' WHERE id='parent'")
        conn.execute("INSERT INTO task_events(task_id,kind,payload,created_at) VALUES ('parent',?,?,?)", tuple(event))
        conn.execute("INSERT INTO tasks VALUES ('grand','Wrong ancestor','running','worker',1,NULL,0,NULL,NULL,'remote')")
        conn.execute("INSERT INTO task_links VALUES ('grand','parent')")
    inputs = collect(db, 'chat')
    graph = inputs['dependency_graph']
    parent = graph['rows']['remote/default/default/parent']
    assert parent['wait']['wait_kind'] == 'clock'
    assert json.loads(parent['events'][-1]['payload'])['awaiting']['why'] == 'Release window'
    bundle = panel_bundle(inputs, now=clock.now)
    row = next(r for r in bundle['tasks'] if r['id'] == 'child')
    dep = owned_card(row, bundle)['detail']['qualified_parents'][0]
    assert wait_leaf(dep, bundle)['id'] == 'parent'
    assert not graph['errors']

