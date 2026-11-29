"""Durable child commit -> parent observer custody, using actual spawned SQLite."""
import pytest

from hermes_cli import kanban_db_sync as sync
from hermes_cli import kanban_sync_apply_budget as budget
from hermes_cli import kanban_sync_apply_worker as worker
from tests.hermes_cli import test_kanban_sync_apply_worker as helpers
from tests.hermes_cli.test_kanban_sync_apply import _ch, _task_fields

database = helpers.database
TASK = 't_0000000000000000'


def lose_committed_ack(database, monkeypatch, *, observers=True):
    with worker.isolated_apply():
        instance = worker.current_worker(database)
        receive = instance.pipe.recv
        def lose_ack():
            message = receive()
            assert message[0] == 'applied'
            raise EOFError('ACK lost after actual child commit')
        monkeypatch.setattr(instance.pipe, 'recv', lose_ack)
        with pytest.raises(worker.ApplyWorkerLost):
            budget.apply_page(database, [_ch(2, 'tasks', TASK, {'status': 'done'}, version=2)],
                              new_cursor=2, observers=observers)
    assert sync.sync_state(database)['cursor'] == 2
    assert database.execute('SELECT status FROM tasks').fetchone()[0] == 'done'


def seed(database):
    sync.set_mode(database, 'primary')
    sync.apply_remote_changes(database, [_ch(1, 'tasks', TASK, _task_fields(status='todo'))],
                              new_cursor=1, observers=False)


def test_lost_ack_recovers_observers_without_reapplying(database, monkeypatch):
    seed(database)
    seen = []
    monkeypatch.setattr(sync, '_after_commit', lambda conn, result, board: seen.append(result))
    lose_committed_ack(database, monkeypatch)
    assert seen == []
    with worker.isolated_apply():
        result = budget.apply_page(database, [], new_cursor=2)
    assert any(item.status_changed == {TASK: 'done'} for item in seen)
    assert result.status_changed == {TASK: 'done'}
    assert result.applied == 0


def test_idle_pull_recovers_lost_ack_even_without_new_feed(database, monkeypatch):
    from hermes_cli import kanban_sync_client as client
    from types import SimpleNamespace
    seed(database)
    seen = []
    monkeypatch.setattr(sync, '_after_commit', lambda conn, result, board: seen.append(result))
    lose_committed_ack(database, monkeypatch)
    hub = SimpleNamespace(changes=lambda *args, **kwargs: {'changes': [], 'next': 2, 'head': 2, 'more': False})
    with worker.isolated_apply():
        pulled = client.pull(database, hub, 'default', observers=True)
    assert seen[0].status_changed == {TASK: 'done'}
    assert pulled.status_changed == {TASK: 'done'}
    assert int(pulled) == 0


def test_shadow_recovery_keeps_scheduling_custody_until_real_consumer(database, monkeypatch):
    from hermes_cli import kanban_sync_apply_receipts as receipts
    from hermes_cli import kanban_awaited_card_wake as acw
    seed(database)
    monkeypatch.setattr(sync, '_after_commit', lambda *args: pytest.fail('shadow observer'))
    lose_committed_ack(database, monkeypatch, observers=False)
    assert receipts.recover(database) == {TASK: 'done'}
    assert receipts.pending(database)
    with pytest.raises(RuntimeError, match='retain pending'):
        receipts.before_rebuild(database)
    calls = []
    def schedule(target, changed, now, **kwargs):
        assert not target.in_transaction
        calls.append(changed)
    monkeypatch.setattr(acw, '_expedite', schedule)
    with receipts.delivery_target(database):
        receipts.recover(database)
    assert calls == [{TASK: 'done'}]
    assert not receipts.pending(database)


def test_failed_scheduling_retains_receipt_without_repeating_observers(database, monkeypatch):
    from hermes_cli import kanban_sync_apply_receipts as receipts
    from hermes_cli import kanban_awaited_card_wake as acw
    seed(database)
    seen = []
    monkeypatch.setattr(sync, '_after_commit', lambda *args: seen.append('hook'))
    lose_committed_ack(database, monkeypatch)
    def fail(*args, **kwargs):
        raise RuntimeError('consumer unavailable')
    monkeypatch.setattr(acw, '_expedite', fail)
    with pytest.raises(RuntimeError, match='consumer unavailable'):
        receipts.recover(database)
    assert seen == ['hook']
    assert receipts.pending(database)
    monkeypatch.setattr(acw, '_expedite', lambda *args, **kwargs: [])
    receipts.recover(database)
    assert seen == ['hook']
    assert not receipts.pending(database)


def test_failed_observer_replays_at_least_once_after_restart(database, monkeypatch):
    from hermes_cli import kanban_sync_apply_receipts as receipts
    seed(database)
    seen = []
    lose_committed_ack(database, monkeypatch)
    def effect_then_crash(*args):
        seen.append('effect')
        raise RuntimeError('crash after effect')
    monkeypatch.setattr(sync, '_after_commit', effect_then_crash)
    with pytest.raises(RuntimeError, match='crash after effect'):
        receipts.recover(database)
    monkeypatch.setattr(sync, '_after_commit', lambda *args: seen.append('effect'))
    receipts.recover(database)
    assert seen == ['effect', 'effect']
    assert not receipts.pending(database)


def test_stage_failure_rolls_back_actual_child_cursor_and_status(database):
    from hermes_cli import kanban_sync_apply_receipts as receipts
    seed(database)
    receipts.ensure(database)
    database.execute('CREATE TRIGGER refuse_result BEFORE INSERT ON kanban_sync_apply_receipts '
                     "BEGIN SELECT RAISE(ABORT,'receipt storage unavailable'); END")
    import sqlite3
    with worker.isolated_apply(), pytest.raises(sqlite3.IntegrityError, match='receipt storage unavailable'):
        budget.apply_page(database, [_ch(2, 'tasks', TASK, {'status': 'done'}, version=2)], new_cursor=2)
    assert sync.sync_state(database)['cursor'] == 1
    assert database.execute('SELECT status FROM tasks').fetchone()[0] == 'todo'
    assert not receipts.pending(database)


def test_settled_idle_recovery_has_no_writes_or_workers(database, monkeypatch):
    from hermes_cli import kanban_sync_apply_receipts as receipts
    seed(database)
    receipts.ensure(database)
    before = database.total_changes
    monkeypatch.setattr(worker, 'ApplyWorker', lambda *args: pytest.fail('idle child'))
    monkeypatch.setattr(sync, '_after_commit', lambda *args: pytest.fail('idle observer'))
    with worker.isolated_apply():
        assert receipts.recover(database) == {}
    assert database.total_changes == before


def test_lost_shadow_ack_expedites_real_waiting_park(database, monkeypatch):
    import time
    from hermes_cli import kanban_sync_apply_receipts as receipts
    from hermes_cli import kanban_db as kb
    from hermes_cli import kanban_wake_check as checks
    from tests.hermes_cli.test_kanban_awaited_card_wake import _park
    from tests.hermes_cli import kanban_sync_support as support
    seed(database)
    previous = sync.set_lease_client(support.FakeLeaseClient())
    try:
        owner = _park(database, f'hermes kanban wait-check task {TASK}')
        due = int(time.time()) + 900
        with kb.write_txn(database):
            database.execute('UPDATE task_wake_checks SET next_at=? WHERE task_id=?', (due, owner))
        lose_committed_ack(database, monkeypatch, observers=False)
        # Same-file task application has its own incidental wake. Reset it to
        # isolate the pending receipt's independent scheduling obligation.
        with kb.write_txn(database):
            database.execute('UPDATE task_wake_checks SET next_at=? WHERE task_id=?', (due, owner))
        assert checks.get_state(database, owner)['next_at'] == due
        with receipts.delivery_target(database):
            receipts.recover(database)
        assert checks.get_state(database, owner)['next_at'] < due
        assert kb.get_task(database, owner).status == 'scheduled'
        assert not receipts.pending(database)
    finally:
        sync.set_lease_client(previous)


def test_receipt_identity_mismatch_is_not_acknowledged(database, monkeypatch):
    from hermes_cli import kanban_sync_apply_receipts as receipts
    from hermes_cli.kanban_db_connect import write_txn
    seed(database)
    lose_committed_ack(database, monkeypatch)
    with write_txn(database):
        database.execute("UPDATE kanban_sync_apply_receipts SET gateway_id='foreign'")
    with pytest.raises(RuntimeError, match='identity mismatch'):
        receipts.recover(database)
    assert receipts.pending(database)
