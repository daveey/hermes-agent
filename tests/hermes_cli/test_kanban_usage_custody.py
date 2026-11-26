"""Accounting obligations survive native replica rebuild and target pickup. [daveey]"""
from dataclasses import replace

import pytest

from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_sync as sync
from hermes_cli import kanban_sync_client as client
from hermes_cli import kanban_worker_node as worker
from hermes_cli.kanban_db_connect import connect_closing
from hermes_cli.kanban_usage_ingress_schema import pending
from tests.hermes_cli import test_kanban_usage_ingress as fixtures

legacy_running = fixtures.legacy_running
running = fixtures.running
delivered = fixtures.delivered


def conflict(delivered):
    path, task, summary, _ = delivered
    fixtures.apply(path, [summary])
    fixtures.apply(path, [replace(summary, fields=dict(summary.fields, task_id='proposed-subject'))])
    return path, task, summary


def test_native_resync_preserves_both_conflict_subjects(delivered, monkeypatch):
    path, task, summary = conflict(delivered)
    monkeypatch.setattr(client, 'shadow_path', lambda slug: path)
    def expired(*args, **kwargs):
        raise client.Resync('expired')
    monkeypatch.setattr(client, 'pull', expired)
    monkeypatch.setattr(client, 'resync', lambda *args, **kwargs: 0)
    monkeypatch.setattr('hermes_cli.kanban_sync_closure_backfill.backfill', lambda *args: {})
    monkeypatch.setattr('hermes_cli.kanban_sync_attachments.transfer_pending', lambda *args: None)
    with client._pulled_replica('default', object(), 'receiver') as (rebuilt, _, did_rebuild):
        assert did_rebuild
        assert pending(rebuilt, task)
        assert pending(rebuilt, 'proposed-subject')
        assert rebuilt.execute('SELECT event_uid FROM usage_sync_retained').fetchone()[0] == summary.uid


def test_target_only_pickup_adopts_obligations_before_claim(delivered, tmp_path):
    path, task, _ = conflict(delivered)
    with connect_closing(path) as replica, connect_closing(tmp_path / 'live.db') as live:
        sync.install_or_remove(live, str(tmp_path / 'live.db'))
        client.ensure_identity(live, 'default', 'executor')
        # Deliberately different local run IDs; obligation identity is immutable UID.
        neighbor = kb.create_task(live, title='ordinary neighbor', assignee='default')
        kb.claim_task(live, neighbor)
        worker.import_cards(live, replica, [task])
        assert pending(live, task)
        assert pending(live, 'proposed-subject')
        with kb.write_txn(live):
            live.execute("UPDATE tasks SET status='ready',current_run_id=NULL,claim_lock=NULL WHERE id=?", (task,))
        assert kb.claim_task(live, task) is None
        assert sync.pop_claim_deferral(task) == 'usage_accounting_pending'


@pytest.mark.parametrize('delivered', [True], indirect=True)
def test_replayed_marker_not_portable_without_canonical_dependencies(delivered, tmp_path):
    path, task, summary, changes = delivered
    fixtures.apply(path, [summary])
    fixtures.apply(path, [c for c in changes if c.table == 'task_runs'])
    with connect_closing(path) as replica, connect_closing(tmp_path / 'empty.db') as dest:
        assert not pending(replica, task)
        sync.install_or_remove(dest, str(tmp_path / 'empty.db'))
        client.ensure_identity(dest, 'default', 'executor')
        from hermes_cli import kanban_usage_custody as custody
        custody.adopt(replica, dest, [task])
        assert pending(dest, task)
        assert dest.execute('SELECT count(*) FROM usage_sync_replayed').fetchone()[0] == 0
        worker.import_cards(dest, replica, [task])
        assert not pending(dest, task)


def test_rebuild_checkpoint_reopens_after_restore_interruption(delivered, monkeypatch):
    path, task, _ = conflict(delivered)
    from hermes_cli import kanban_usage_custody as custody
    with connect_closing(path) as conn:
        custody.save_rebuild(conn, path)
    checkpoint = path.with_suffix('.usage-custody.json')
    original = checkpoint.read_bytes()
    monkeypatch.setattr(client, 'shadow_path', lambda slug: path)
    with monkeypatch.context() as patch:
        def fail(*args):
            raise OSError('restore interrupted')
        patch.setattr(custody, 'restore', fail)
        with pytest.raises(OSError, match='restore interrupted'):
            client.open_shadow('default', 'receiver')
    assert checkpoint.read_bytes() == original
    with client.open_shadow('default', 'receiver') as conn:
        assert pending(conn, task)
    assert not checkpoint.exists()


def test_foreign_board_cannot_adopt_retention(delivered, tmp_path):
    from hermes_cli import kanban_usage_custody as custody
    from hermes_state_runtime import RuntimeStoreError
    path, task, _ = conflict(delivered)
    with connect_closing(path) as source, connect_closing(tmp_path / 'foreign.db') as dest:
        sync.install_or_remove(dest, str(tmp_path / 'foreign.db'))
        client.ensure_identity(dest, 'other-board', 'executor')
        with pytest.raises(RuntimeStoreError, match='usage_custody_board_mismatch'):
            custody.adopt(source, dest, [task])
        assert not pending(dest, task)


def test_replay_marker_cannot_outlive_its_canonical_event(delivered):
    path, task, summary, _ = delivered
    # Force a genuine dependency and local replay marker.
    from hermes_cli import kanban_usage_ingress as ingress
    with connect_closing(path) as conn, kb.write_txn(conn):
        ingress.retain(conn, summary, 'dependency')
    fixtures.apply(path, [summary])
    with connect_closing(path) as conn:
        assert not pending(conn, task)
        with kb.write_txn(conn):
            conn.execute('DELETE FROM task_events WHERE uid=?', (summary.uid,))
        assert pending(conn, task)
    fixtures.apply(path, [summary])
    with connect_closing(path) as conn:
        assert not pending(conn, task)


def test_conflict_observation_cannot_hide_behind_earlier_replay(delivered):
    path, task, summary, _ = delivered
    from hermes_cli import kanban_usage_ingress as ingress
    with connect_closing(path) as conn, kb.write_txn(conn):
        ingress.retain(conn, summary, 'dependency')
    fixtures.apply(path, [summary])
    with connect_closing(path) as conn:
        assert not pending(conn, task)
        with kb.write_txn(conn):
            ingress.retain(conn, summary, 'conflict')
        assert pending(conn, task)


def test_cross_file_page_commit_is_fenced_from_live_writer(delivered, tmp_path, monkeypatch):
    import sqlite3
    from hermes_cli import kanban_usage_custody as custody
    path, _, summary, _ = delivered
    live_path = tmp_path / 'live.db'
    with connect_closing(path) as replica, connect_closing(live_path) as live:
        sync.install_or_remove(live, str(live_path))
        client.ensure_identity(live, 'default', 'executor')
        original = custody.mirror
        def paused(source):
            # Actual post-replica-COMMIT boundary, before live hold adoption.
            with sqlite3.connect(live_path, timeout=0) as competing:
                with pytest.raises(sqlite3.OperationalError, match='locked'):
                    competing.execute('BEGIN IMMEDIATE')
            original(source)
        monkeypatch.setattr(custody, 'mirror', paused)
        with custody.mirroring(live):
            sync.apply_remote_changes(replica, [replace(summary, origin_gateway='unbound')], new_cursor=1000, observers=False)


def test_claim_reads_committed_replica_hold_if_sync_dies_before_mirroring(delivered, tmp_path, monkeypatch):
    path, task, summary, _ = delivered
    fixtures.apply(path, [summary])
    live_path = tmp_path / 'live.db'
    with connect_closing(path) as replica, connect_closing(live_path) as live:
        sync.install_or_remove(live, str(live_path))
        client.ensure_identity(live, 'default', 'executor')
        worker.import_cards(live, replica, [task])
        assert not pending(live, task)
        # Committed replica evidence, with no live mirror: captured crash shape.
        fixtures.apply(path, [replace(summary, origin_gateway='unbound')])
        monkeypatch.setattr(client, 'shadow_path', lambda slug: path)
        with kb.write_txn(live):
            live.execute("UPDATE tasks SET status='ready',current_run_id=NULL,claim_lock=NULL WHERE id=?", (task,))
        assert kb.claim_task(live, task) is None
        assert sync.pop_claim_deferral(task) == 'usage_accounting_pending'


@pytest.mark.platforms('posix')
def test_sigkill_after_native_unlink_recovers_exact_retained_wire(delivered, monkeypatch):
    import subprocess
    import sys
    from pathlib import Path
    path, task, _ = conflict(delivered)
    with connect_closing(path) as conn:
        before = [tuple(row) for row in conn.execute('SELECT * FROM usage_sync_retained')]
    helper = Path(__file__).resolve().parents[1] / 'gateway/fixtures/usage_custody_crash.py'
    result = subprocess.run([sys.executable, str(helper), str(path)], capture_output=True, text=True, timeout=45, check=False)
    assert result.returncode == -9, result.stdout + result.stderr
    assert not path.exists()
    assert path.with_suffix('.usage-custody.json').exists()
    monkeypatch.setattr(client, 'shadow_path', lambda slug: path)
    conn = client.open_shadow('default', 'receiver')
    try:
        assert [tuple(row) for row in conn.execute('SELECT * FROM usage_sync_retained')] == before
        assert pending(conn, task) and pending(conn, 'proposed-subject')
    finally:
        conn.close()


@pytest.mark.platforms('posix')
def test_sigkill_after_replica_commit_does_not_admit_from_stale_live(delivered, tmp_path, monkeypatch):
    import subprocess
    import sys
    from pathlib import Path
    path, task, summary, _ = delivered
    fixtures.apply(path, [summary])
    live_path = tmp_path / 'live.db'
    with connect_closing(path) as replica, connect_closing(live_path) as live:
        sync.install_or_remove(live, str(live_path))
        client.ensure_identity(live, 'default', 'executor')
        worker.import_cards(live, replica, [task])
        with kb.write_txn(live):
            live.execute("UPDATE tasks SET status='ready',current_run_id=NULL,claim_lock=NULL WHERE id=?", (task,))
    helper = Path(__file__).resolve().parents[1] / 'gateway/fixtures/usage_custody_crash.py'
    result = subprocess.run([sys.executable, str(helper), '--mirror-crash', str(path), str(live_path)],
                            capture_output=True, text=True, timeout=45, check=False)
    assert result.returncode == -9, result.stdout + result.stderr
    monkeypatch.setattr(client, 'shadow_path', lambda slug: path)
    with connect_closing(path) as replica, connect_closing(live_path) as live:
        assert sync.sync_state(replica)['cursor'] == 12345
        assert pending(replica, task) and not pending(live, task)
        assert kb.claim_task(live, task) is None
        assert sync.pop_claim_deferral(task) == 'usage_accounting_pending'
        neighbor = kb.create_task(live, title='independent healthy progress', assignee='default')
        assert kb.claim_task(live, neighbor) is not None


def test_unrestored_checkpoint_with_missing_replica_blocks_claim(delivered, tmp_path, monkeypatch):
    from hermes_cli import kanban_usage_custody as custody
    path, task, summary, _ = delivered
    fixtures.apply(path, [summary])
    live_path = tmp_path / 'live.db'
    with connect_closing(path) as source, connect_closing(live_path) as live:
        sync.install_or_remove(live, str(live_path))
        client.ensure_identity(live, 'default', 'executor')
        worker.import_cards(live, source, [task])
        fixtures.apply(path, [replace(summary, origin_gateway='unbound')])
        custody.save_rebuild(source, path)
        with kb.write_txn(live):
            live.execute("UPDATE tasks SET status='ready',current_run_id=NULL,claim_lock=NULL WHERE id=?", (task,))
    path.unlink()
    monkeypatch.setattr(client, 'shadow_path', lambda slug: path)
    with connect_closing(live_path) as live:
        assert kb.claim_task(live, task) is None
        assert sync.pop_claim_deferral(task) == 'usage_accounting_unavailable'
    recovered = client.open_shadow('default', 'receiver')
    try:
        assert pending(recovered, task)
    finally:
        recovered.close()
    with connect_closing(live_path) as live:
        assert kb.claim_task(live, task) is None
        assert sync.pop_claim_deferral(task) == 'usage_accounting_pending'


def test_committed_page_publishes_hold_before_later_pull_failure(delivered, tmp_path):
    from hermes_cli import kanban_usage_custody as custody
    path, task, summary, _ = delivered
    with connect_closing(path) as replica, connect_closing(tmp_path / 'live.db') as live:
        sync.install_or_remove(live, str(tmp_path / 'live.db'))
        client.ensure_identity(live, 'default', 'executor')
        with pytest.raises(OSError, match='next page failed'):
            with custody.mirroring(live):
                sync.apply_remote_changes(replica, [replace(summary, origin_gateway='unbound')], new_cursor=1000, observers=False)
                raise OSError('next page failed')
        assert pending(live, task)
        assert sync.sync_state(replica)['cursor'] == 1000
