"""Real spawn-process apply custody; no production Board or credentials."""
from pathlib import Path
from itertools import pairwise

import pytest

from hermes_cli import kanban_db_sync as sync
from hermes_cli import kanban_sync_apply_budget as budget
from tests.hermes_cli import kanban_sync_support as support
from tests.hermes_cli.test_kanban_sync_apply import _ch, _task_fields


@pytest.fixture
def database(tmp_path, monkeypatch):
    home = support.kanban_home(tmp_path, monkeypatch)
    yield from support.synced_conn(home)


def test_isolated_prefix_commits_and_observes_in_parent(database, monkeypatch):
    from hermes_cli import kanban_sync_apply_worker as worker
    sync.apply_remote_changes(database, [_ch(1, 'tasks', 't_0000000000000000', _task_fields(status='todo'))], new_cursor=1, observers=False)
    observed = []
    original = sync._after_commit
    def observe(conn, result, board):
        assert conn is database
        assert not conn.in_transaction
        assert sync.sync_state(conn)['cursor'] == 2
        observed.append(result.status_changed)
        original(conn, result, board)
    monkeypatch.setattr(sync, '_after_commit', observe)
    with worker.isolated_apply():
        result = budget.apply_page(database, [_ch(2, 'tasks', 't_0000000000000000', {'status': 'ready'}, version=2)], new_cursor=2)
    assert result.applied == 1
    assert observed == [{'t_0000000000000000': 'ready'}]
    assert sync.consume_dispatcher_wake()
    assert database.execute('SELECT status FROM tasks').fetchone()[0] == 'ready'


def test_invalid_prefix_rolls_back_without_observers(database, monkeypatch):
    from hermes_cli import kanban_sync_apply_worker as worker
    sync.apply_remote_changes(database, [_ch(1, 'tasks', 't_0000000000000000', _task_fields(status='todo'))], new_cursor=1, observers=False)
    monkeypatch.setattr(sync, '_after_commit', lambda *args: pytest.fail('uncommitted observer'))
    with worker.isolated_apply(), pytest.raises(ValueError, match='unknown table'):
        budget.apply_page(database, [_ch(2, 'tasks', 't_0000000000000000', {'status': 'ready'}, version=2), _ch(3, 'untrusted', 'no', {})], new_cursor=3)
    assert sync.sync_state(database)['cursor'] == 1
    assert database.execute('SELECT status FROM tasks').fetchone()[0] == 'todo'


def test_child_is_joined_at_scope_exit(database):
    from hermes_cli import kanban_sync_apply_worker as worker
    with worker.isolated_apply():
        instance = worker.current_worker(database)
        process = instance.process
        assert process.is_alive()
        assert process.pid != __import__('os').getpid()
    assert not process.is_alive()
    assert process.exitcode == 0


def test_dead_child_never_falls_back_or_advances(database):
    from hermes_cli import kanban_sync_apply_worker as worker
    with worker.isolated_apply():
        instance = worker.current_worker(database)
        instance.process.kill()
        instance.process.join(10)
        with pytest.raises(worker.ApplyWorkerLost):
            budget.apply_page(database, [], new_cursor=10)
    assert sync.sync_state(database)['cursor'] == 0


def test_profile_home_is_bound_in_child(database, tmp_path):
    from hermes_cli import kanban_sync_apply_worker as worker
    from agent.runtime_scope import bind_profile_scope
    home = tmp_path / 'secondary'
    home.mkdir()
    (home / 'config.yaml').write_text('{}\n')
    with bind_profile_scope(home), worker.isolated_apply():
        instance = worker.current_worker(database)
        assert Path(instance.home) == home
        assert instance.child_home == str(home)


def test_memory_and_attached_connections_refuse_worker(database):
    from hermes_cli import kanban_sync_apply_worker as worker
    database.execute("ATTACH DATABASE ':memory:' AS untrusted")
    with worker.isolated_apply(), pytest.raises(ValueError, match='main database'):
        worker.current_worker(database)


def test_isolation_preserves_revision_credit_order(database):
    from hermes_cli import kanban_sync_apply_worker as worker
    from hermes_cli import kanban_sync_own_writes as credits
    from hermes_cli.kanban_sync_repair_revision import ensure_revision
    from hermes_cli.kanban_db_connect import write_txn
    sync.apply_remote_changes(database, [_ch(1, 'tasks', 't_0000000000000000', _task_fields(status='todo'))], new_cursor=1, observers=False)
    ensure_revision(database)
    before = sync._repair_revision(database)
    with credits.credited(database), worker.isolated_apply():
        with write_txn(database):
            database.execute("UPDATE tasks SET title='before child'")
        budget.apply_page(database, [_ch(2, 'tasks', 't_0000000000000000', {'status': 'ready'}, version=2)], new_cursor=2, observers=False)
        with write_txn(database):
            database.execute("UPDATE tasks SET title='after child'")
    steps = credits.take(database)
    assert steps[0][0] == before
    assert steps[-1][1] == sync._repair_revision(database)
    assert all(left[1] == right[0] for left, right in pairwise(steps))


def test_unknown_temp_guard_is_never_silently_omitted(database):
    from hermes_cli import kanban_sync_apply_worker as worker
    database.execute("CREATE TEMP TRIGGER extra_guard BEFORE UPDATE ON main.tasks BEGIN SELECT RAISE(ABORT,'guarded'); END")
    with worker.isolated_apply(), pytest.raises(worker.ApplyWorkerLost):
        worker.current_worker(database)


def test_page_releases_child_before_parent_handle_can_leave(database):
    from hermes_cli import kanban_sync_apply_worker as worker
    with worker.isolated_apply():
        process = worker.current_worker(database).process
        budget.apply_page(database, [], new_cursor=0, observers=False)
        assert not process.is_alive()


def test_detached_database_is_not_reenabled_by_child(database):
    from hermes_cli import kanban_sync_apply_worker as worker
    with worker.isolated_apply():
        worker.current_worker(database)
        sync.set_mode(database, 'off')
        with pytest.raises(RuntimeError, match='not enabled'):
            budget.apply_page(database, [], new_cursor=10, observers=False)
    assert sync.sync_state(database)['cursor'] == 0


def test_real_child_vm_interrupt_is_bounded_and_rolls_back(database, caplog):
    from hermes_cli import kanban_sync_apply_worker as worker
    sync.apply_remote_changes(database, [_ch(1, 'tasks', 't_0000000000000000', _task_fields(status='todo'))], new_cursor=1, observers=False)
    database.execute('CREATE TRIGGER oversized_work AFTER UPDATE OF body ON tasks BEGIN '
                     'SELECT sum(x) FROM (WITH RECURSIVE work(x) AS (VALUES(0) UNION ALL '
                     'SELECT x+1 FROM work WHERE x<1000000000) SELECT x FROM work); END')
    with worker.isolated_apply(), caplog.at_level('INFO'), pytest.raises(budget.ApplyBudgetExceeded, match='SQLite VM budget'):
        budget.apply_page(database, [_ch(2, 'tasks', 't_0000000000000000', {'body': 'too much work'}, version=2)], new_cursor=2, observers=False)
    assert sync.sync_state(database)['cursor'] == 1
    assert database.execute('SELECT body FROM tasks').fetchone()[0] != 'too much work'
    assert sum('feed budget retry' in record.message for record in caplog.records) == 1
