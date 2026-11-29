"""A usage-migration-added task_events.uid column must not flip a never-synced board to synced. [daveey]"""
from hermes_cli import kanban_db as kb
from hermes_cli.kanban_execution_source import assemble


def test_bare_uid_column_is_not_sync_identity(board):
    assert 'uid' in {r[1] for r in board.execute('PRAGMA table_info(task_events)')}
    assert 'uid' not in {r[1] for r in board.execute('PRAGMA table_info(task_runs)')}
    task = kb.create_task(board, title='Work', assignee='worker')
    assert not assemble(board, [task], board='default', gateway='fixture', profile='default', observed_at=1)[task]['synced']


def test_real_event_uid_still_means_synced(board):
    task = kb.create_task(board, title='Work', assignee='worker')
    with kb.write_txn(board):
        board.execute("UPDATE task_events SET uid='u1' WHERE task_id=?", (task,))
    assert assemble(board, [task], board='default', gateway='fixture', profile='default', observed_at=1)[task]['synced']
