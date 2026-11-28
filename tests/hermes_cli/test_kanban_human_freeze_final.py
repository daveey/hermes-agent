"""Final freeze branch with capture performed in test body, never setup."""
import pytest

from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_connect as kbc
from hermes_cli import kanban_db_sync as sync
from hermes_cli import kanban_human_unblock as human
from tests.hermes_cli import test_kanban_human_unblock as helpers

kanban_home = helpers.kanban_home


@pytest.mark.parametrize('resolution', ['resolved', 'unresolved'])
def test_no_previous_command_captures_owned_bytes_without_setup_shortcut(kanban_home, resolution):
    helpers.support.write_routed_sync_config(kanban_home, True)
    with kbc.connect_closing() as conn:
        sync.set_identity(conn, 'board', 'home')
        sync.set_mode(conn, 'primary')
        task = kb.create_task(conn, title='fresh explicit command', assignee='default')
        owned = human.freeze(conn, 'board', 'home', task,
                             helpers.snapshot() | {'resolution': resolution}, None, lambda c: None)
        assert owned['delivery_state'] == 'pending'
        assert human.pending(conn, task) == owned
        row = dict(conn.execute('SELECT * FROM kanban_sync_outbox WHERE op_id=?', (owned['op_id'],)).fetchone())
        assert human.canonical(human.outbound(conn, row)) == owned['request_json']


@pytest.mark.parametrize('resolution', ['resolved', 'unresolved'])
def test_applied_reuse_requires_positive_observation_with_capture_in_body(kanban_home, resolution):
    helpers.support.write_routed_sync_config(kanban_home, True)
    with kbc.connect_closing() as conn:
        sync.set_identity(conn, 'board', 'home')
        sync.set_mode(conn, 'primary')
        task = kb.create_task(conn, title='completed explicit command', assignee='default')
        first = human.freeze(conn, 'board', 'home', task, helpers.snapshot(), None, lambda c: None)
        row = dict(conn.execute('SELECT * FROM kanban_sync_outbox WHERE op_id=?', (first['op_id'],)).fetchone())
        with kb.write_txn(conn):
            human.record_result(conn, row, {'client_op_id': first['op_id'], 'status': 'applied'})
        current = human.freeze(conn, 'board', 'home', task,
                               helpers.snapshot() | {'resolution': resolution}, None, lambda c: None)
        assert (current['op_id'] == first['op_id']) == (resolution == 'resolved')
        assert current['delivery_state'] == ('applied' if resolution == 'resolved' else 'pending')
