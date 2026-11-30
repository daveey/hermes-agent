"""Connection-local recorders must exist before isolated prefix custody starts."""
from pathlib import Path

import pytest

from hermes_cli import kanban_db_connect as kbc
from hermes_cli import kanban_db_sync as sync
from hermes_cli import kanban_sync_apply_budget as budget
from hermes_cli import kanban_sync_apply_worker as worker
from tests.hermes_cli import kanban_sync_support as support
from tests.hermes_cli.test_kanban_sync_apply import _ch, _task_fields


@pytest.fixture
def database(tmp_path, monkeypatch):
    home = support.kanban_home(tmp_path, monkeypatch)
    yield from support.synced_conn(home)


@pytest.mark.parametrize('observers', [False, True])
def test_warm_connection_applies_multiple_prefixes(database, monkeypatch, observers):
    monkeypatch.setattr(budget, 'MAX_ROWS', 1)
    path = Path(database.execute('PRAGMA database_list').fetchone()[2])
    with kbc.connect_closing(path) as warm:
        assert not worker._temp_schema(warm)
        changes = [_ch(i, 'tasks', f't_{i:016x}', _task_fields(status='todo')) for i in (1, 2)]
        with worker.isolated_apply():
            result = budget.apply_page(warm, changes, new_cursor=2, observers=observers)
        assert result.applied == 2
        assert sync.sync_state(warm)['cursor'] == 2
        assert warm.execute('SELECT count(*) FROM tasks').fetchone()[0] == 2


def test_new_guard_between_prefixes_still_refuses(database, monkeypatch):
    monkeypatch.setattr(budget, 'MAX_ROWS', 1)
    original = worker.apply_prefix
    calls = []
    def apply(conn, *args, **kwargs):
        result = original(conn, *args, **kwargs)
        calls.append(result)
        conn.execute("CREATE TEMP TRIGGER added_guard BEFORE INSERT ON main.tasks "
                     "BEGIN SELECT RAISE(ABORT,'guarded'); END")
        return result
    monkeypatch.setattr(worker, 'apply_prefix', apply)
    changes = [_ch(i, 'tasks', f't_{i:016x}', _task_fields(status='todo')) for i in (1, 2)]
    with worker.isolated_apply(), pytest.raises(worker.ApplyWorkerLost, match='temporary schema changed'):
        budget.apply_page(database, changes, new_cursor=2)
    assert len(calls) == 1
    assert sync.sync_state(database)['cursor'] == 1
    assert database.execute('SELECT count(*) FROM tasks').fetchone()[0] == 1
