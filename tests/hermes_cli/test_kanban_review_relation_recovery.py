"""Known review obligations survive native snapshot rebuilds and restart.

Transport fixtures are not authenticated approval or dispatch proof.
"""
from __future__ import annotations

import json

import pytest

from hermes_cli import kanban_db_sync as sync
from hermes_cli import kanban_sync_client as client
from tests.hermes_cli import test_kanban_review_relation_sync as fixtures

@pytest.fixture
def home(tmp_path, monkeypatch):
    result = fixtures.support.kanban_home(tmp_path, monkeypatch)
    fixtures.support.write_sync_config(result, True)
    return result


conn = fixtures.conn
TABLES = fixtures.TABLES


@pytest.mark.parametrize('payload', [b'\xff', b'{'])
def test_corrupt_checkpoint_is_typed_and_sibling_progresses(home, monkeypatch, payload):
    from hermes_cli import kanban_review_relation_recovery as recovery
    from tests.hermes_cli.kanban_sync_fake_board import FakeService
    path = client.shadow_path('bad')
    path.parent.mkdir(parents=True, exist_ok=True)
    recovery.marker(path).write_bytes(payload)
    seen = []

    def board(slug, dbpath, hub, gateway):
        seen.append(slug)
        if slug == 'bad':
            with client._pulled_replica(slug, hub, gateway):
                pytest.fail('corrupt checkpoint cannot yield')
        return client.RoundResult(board=slug, mode='shadow')

    monkeypatch.setattr(client, 'sync_board', board)
    result = client.sync_all_once(FakeService().hub('home'),
                                  boards=[('bad', path), ('healthy', home / 'healthy.db')])
    assert seen == ['bad', 'healthy']
    assert result[0].error.startswith('ReviewRelationConflict:')
    assert result[1].error is None
    assert recovery.marker(path).read_bytes() == payload
    client.refusal.cleared('bad')


def test_restore_serializes_cursor_with_a_real_competing_writer(conn, home, monkeypatch):
    from hermes_cli import kanban_db_connect as kbc
    from hermes_cli import kanban_review_relation_recovery as recovery
    import sqlite3

    seed(conn)
    path = home / 'checkpoint.db'
    recovery.save(conn, path, 'default', stop_unfreeze=False)
    data = recovery.load(path, 'default')
    other = kbc.connect(home / 'kanban.db')
    other.execute('PRAGMA busy_timeout=1')
    apply_remote = sync.apply_remote_changes
    blocked = []

    def contender(db, changes, **kwargs):
        try:
            other.execute('UPDATE kanban_sync_state SET cursor=500')
            other.commit()
            blocked.append(False)
        except sqlite3.OperationalError as exc:
            other.rollback()
            assert 'locked' in str(exc)
            blocked.append(True)
        return apply_remote(db, changes, **kwargs)

    try:
        monkeypatch.setattr(sync, 'apply_remote_changes', contender)
        recovery.restore(conn, data)
        assert blocked == [True]
        assert sync.sync_state(conn)['cursor'] == 8
        # The writer is delayed, not lost; after restore it advances normally.
        other.execute('UPDATE kanban_sync_state SET cursor=500')
        other.commit()
        assert sync.sync_state(conn)['cursor'] == 500
        assert fixtures.records(conn, TABLES[2])[0]['outcome'] == 'approve'
    finally:
        other.close()


def seed(conn):
    fixtures.apply(conn, *(fixtures.change(table) for table in TABLES), cursor=7)
    fixtures.apply(conn, fixtures.change(TABLES[2], version=2, outcome='approve',
                                        completion_event_uid='done', closed_at=3), cursor=8)


def canonical(*, missing=None, stale=False, fail=None, advertised=True):
    hub, calls = fixtures.snapshot_hub(advertised=advertised)
    original = hub.snapshot_page

    def page(board, table, after=''):
        if table == fail:
            raise OSError('snapshot interrupted')
        result = original(board, table, after)
        if table == missing:
            result['rows'] = []
        if table == TABLES[2] and not stale:
            result['rows'] = [fixtures.row(table, version=2, outcome='approve',
                                           completion_event_uid='done', closed_at=3)]
        return result

    hub.snapshot_page = page
    return hub, calls


@pytest.mark.parametrize('bad', ['missing', 'stale'])
def test_snapshot_requires_actual_canonical_coverage_not_restored_presence(conn, bad):
    seed(conn)
    hub, _ = canonical(missing=TABLES[1] if bad == 'missing' else None, stale=bad == 'stale')
    with pytest.raises(ValueError, match='coverage'):
        client.resync(conn, hub, 'default', observers=False)
    assert sync.sync_state(conn)['cursor'] == 8
    assert fixtures.records(conn, TABLES[2])[0]['outcome'] == 'approve'


def test_checkpoint_survives_unlink_and_reopen_then_requires_snapshot(home, monkeypatch):
    from hermes_cli import kanban_review_relation_recovery as recovery
    client.shadow_path('default').parent.mkdir(parents=True, exist_ok=True)
    path = client.shadow_path('default')
    replica = client.open_shadow('default', 'home')
    seed(replica)
    expected = {table: fixtures.records(replica, table) for table in TABLES}
    recovery.save(replica, path, 'default', stop_unfreeze=True)
    replica.close()
    path.unlink()
    rebuilt = client.open_shadow('default', 'home')
    for table in TABLES:
        assert fixtures.records(rebuilt, table) == expected[table]
    assert sync.sync_state(rebuilt)['cursor'] == 0
    rebuilt.close()
    assert recovery.load(path, 'default')['stop_unfreeze'] is True
    hub, calls = canonical()
    hub.changes = lambda *args: pytest.fail('unfinished rebuild must not pull ordinary feed')
    # Disable unrelated backfill/attachment transport only, not snapshot/rebuild.
    from hermes_cli import kanban_sync_closure_backfill, kanban_sync_attachments
    monkeypatch.setattr(kanban_sync_closure_backfill, 'backfill', lambda *a: {})
    monkeypatch.setattr(kanban_sync_attachments, 'transfer_pending', lambda *a: None)
    with client._pulled_replica('default', hub, 'home', max_pages=0) as (db, _, did_rebuild):
        assert did_rebuild
        assert sync.sync_state(db)['cursor'] == 20
        for table in TABLES:
            assert fixtures.records(db, table) == expected[table]
        assert db.execute('SELECT count(*) FROM kanban_sync_outbox').fetchone()[0] == 0
        assert db.execute('SELECT count(*) FROM task_runs').fetchone()[0] == 0
    assert calls
    assert recovery.load(path, 'default') is None


def test_failed_snapshot_restart_keeps_checkpoint_and_original_seal(home, monkeypatch):
    from hermes_cli import kanban_review_relation_recovery as recovery
    path = client.shadow_path('default')
    db = client.open_shadow('default', 'home')
    seed(db)
    recovery.save(db, path, 'default', stop_unfreeze=False)
    db.close()
    hub, _ = canonical(fail=TABLES[2])
    with pytest.raises(OSError, match='interrupted'):
        with client._pulled_replica('default', hub, 'home'):
            pytest.fail('cannot yield partial snapshot')
    assert recovery.load(path, 'default') is not None
    db = client.open_shadow('default', 'home')
    assert sync.sync_state(db)['cursor'] == 0
    assert fixtures.records(db, TABLES[2])[0]['outcome'] == 'approve'
    db.close()
    from hermes_cli import kanban_sync_closure_backfill, kanban_sync_attachments
    monkeypatch.setattr(kanban_sync_closure_backfill, 'backfill', lambda *a: {})
    monkeypatch.setattr(kanban_sync_attachments, 'transfer_pending', lambda *a: None)
    healthy, _ = canonical()
    with client._pulled_replica('default', healthy, 'home') as (db, _, rebuilt):
        assert rebuilt and sync.sync_state(db)['cursor'] == 20
    assert recovery.load(path, 'default') is None


def test_checkpoint_bad_or_foreign_is_not_empty(conn, home):
    from hermes_cli import kanban_review_relation_recovery as recovery
    seed(conn)
    path = home / 'rebuild.db'
    recovery.save(conn, path, 'default', stop_unfreeze=False)
    with pytest.raises(ValueError, match='checkpoint'):
        recovery.load(path, 'foreign')
    recovery.marker(path).write_text('{', encoding='utf-8')
    with pytest.raises(ValueError, match='checkpoint'):
        recovery.load(path, 'default')


def test_old_board_after_unlink_keeps_checkpoint(home):
    from hermes_cli import kanban_review_relation_recovery as recovery
    path = client.shadow_path('default')
    db = client.open_shadow('default', 'home')
    seed(db)
    recovery.save(db, path, 'default', stop_unfreeze=False)
    db.close()
    path.unlink()
    hub, _ = canonical(advertised=False)
    with pytest.raises(client.SyncUnavailable, match='retained'):
        with client._pulled_replica('default', hub, 'home'):
            pytest.fail('old Board cannot certify preserved review evidence')
    assert recovery.load(path, 'default') is not None


@pytest.mark.parametrize('mutation', ['binding', 'seal', 'equal_version'])
def test_snapshot_conflicts_preserve_evidence_and_cursor(conn, mutation):
    seed(conn)
    hub, _ = canonical()
    original = hub.snapshot_page

    def page(board, table, after=''):
        result = original(board, table, after)
        if table == TABLES[2]:
            updates = {'version': 3}
            if mutation == 'binding':
                updates['request_uid'] = 'other'
            elif mutation == 'seal':
                updates['completion_event_uid'] = 'other'
            else:
                updates = {'version': 2, 'hlc': 'different'}
            result['rows'][0].update(updates)
        return result

    hub.snapshot_page = page
    with pytest.raises(ValueError, match='immutable|conflict'):
        client.resync(conn, hub, 'default', observers=False)
    assert sync.sync_state(conn)['cursor'] == 8
    assert fixtures.records(conn, TABLES[2])[0]['completion_event_uid'] == 'done'


def test_withheld_newer_canonical_row_cannot_certify_local_older_row(conn, monkeypatch):
    seed(conn)
    hub, _ = canonical()
    original = hub.snapshot_page

    def page(board, table, after=''):
        result = original(board, table, after)
        if table == TABLES[2]:
            result['rows'][0]['version'] = 3
        return result

    hub.snapshot_page = page
    from hermes_cli import kanban_sync_quarantine as quarantine
    # Real snapshot/apply with the certification seam withholding newer evidence;
    # no quarantine release/disposition is simulated.
    monkeypatch.setattr(quarantine, 'certified_page',
                        lambda conn, hub, board, changes: [c for c in changes if c.table != TABLES[2]])
    with pytest.raises(ValueError, match='not materialized'):
        client.resync(conn, hub, 'default', observers=False)
    assert sync.sync_state(conn)['cursor'] == 8
    assert fixtures.records(conn, TABLES[2])[0]['version'] == 2


def test_newer_same_seal_materializes_with_foreign_partition(conn):
    seed(conn)
    hub, _ = canonical()
    original = hub.snapshot_page

    def page(board, table, after=''):
        result = original(board, table, after)
        if table == TABLES[2]:
            result['rows'][0].update(version=3, origin_gateway='new-home')
        return result

    hub.snapshot_page = page
    client.resync(conn, hub, 'default', observers=False, partition='unrelated-gateway')
    assert sync.sync_state(conn)['cursor'] == 20
    assert fixtures.records(conn, TABLES[2])[0]['version'] == 3
    assert fixtures.records(conn, TABLES[2])[0]['outcome'] == 'approve'


def test_corrupt_checksum_and_foreign_gateway_refuse_restore(conn, home):
    from hermes_cli import kanban_review_relation_recovery as recovery
    seed(conn)
    path = home / 'rebuild.db'
    recovery.save(conn, path, 'default', stop_unfreeze=True)
    data = recovery.load(path, 'default')
    data['rows'][TABLES[2]][0]['outcome'] = 'request_changes'
    recovery.marker(path).write_text(json.dumps(data), encoding='utf-8')
    with pytest.raises(ValueError, match='checkpoint'):
        recovery.load(path, 'default')
    recovery.marker(path).unlink()
    recovery.save(conn, path, 'default', stop_unfreeze=False)
    sync.set_identity(conn, 'default', 'foreign-gateway')
    with pytest.raises(ValueError, match='foreign local identity'):
        recovery.restore(conn, recovery.load(path, 'default'))


@pytest.mark.parametrize('crash_at', ['before_unlink', 'after_cursor'])
def test_rebuild_crash_windows_force_retry_and_preserve_sticky_unfreeze(home, monkeypatch, crash_at):
    from hermes_cli import kanban_review_relation_recovery as recovery
    from hermes_cli import kanban_sync_replica_unfreeze as unfreeze
    from hermes_cli import kanban_sync_closure_backfill, kanban_sync_attachments
    from pathlib import Path
    path = client.shadow_path('default')
    db = client.open_shadow('default', 'home')
    seed(db)
    db.close()
    unfreeze.begin(path)
    hub, _ = canonical()
    with monkeypatch.context() as patch:
        if crash_at == 'before_unlink':
            original = Path.unlink

            def unlink(target, *args, **kwargs):
                if target == path:
                    raise OSError('crash window')
                return original(target, *args, **kwargs)

            patch.setattr(Path, 'unlink', unlink)
        else:
            def finish(*args):
                raise OSError('crash window')
            patch.setattr(recovery, 'finish', finish)
        with pytest.raises(OSError, match='crash window'):
            with client._pulled_replica('default', hub, 'home'):
                pytest.fail('unfinished attempt cannot yield')
    assert recovery.load(path, 'default')['stop_unfreeze'] is True
    hub.changes = lambda *args: pytest.fail('must retry snapshot')
    monkeypatch.setattr(kanban_sync_closure_backfill, 'backfill', lambda *a: {})
    monkeypatch.setattr(kanban_sync_attachments, 'transfer_pending', lambda *a: None)
    with client._pulled_replica('default', hub, 'home', max_pages=0) as (db, _, rebuilt):
        assert rebuilt and sync.sync_state(db)['cursor'] == 20
        assert fixtures.records(db, TABLES[2])[0]['outcome'] == 'approve'
    assert recovery.load(path, 'default') is None


def test_failed_checkpoint_publication_never_unlinks_database(home, monkeypatch):
    from hermes_cli import kanban_review_relation_recovery as recovery
    path = client.shadow_path('default')
    db = client.open_shadow('default', 'home')
    seed(db)
    db.close()

    def floor(*a, **k):
        raise client.Resync('floor')

    def fail(*a, **k):
        raise OSError('checkpoint fsync failed')

    monkeypatch.setattr(client, 'pull', floor)
    monkeypatch.setattr(recovery, '_fsync_directory', fail)
    hub, _ = canonical()
    with pytest.raises(OSError, match='checkpoint fsync'):
        with client._pulled_replica('default', hub, 'home'):
            pytest.fail('no unsafe unlink')
    assert path.exists()
    db = client.open_shadow('default', 'home')
    try:
        assert sync.sync_state(db)['cursor'] == 8
        assert fixtures.records(db, TABLES[2])[0]['outcome'] == 'approve'
    finally:
        db.close()


@pytest.mark.parametrize('identity', [('foreign-board', 'home'), ('default', 'foreign-gateway')])
def test_restore_refuses_each_local_identity_component(conn, home, identity):
    from hermes_cli import kanban_review_relation_recovery as recovery
    from hermes_cli import kanban_review_relation_sync as reviews
    seed(conn)
    path = home / 'restore.db'
    recovery.save(conn, path, 'default', stop_unfreeze=False)
    data = recovery.load(path, 'default')
    before = {table: fixtures.records(conn, table) for table in TABLES}
    sync.set_identity(conn, *identity)
    with pytest.raises(reviews.ReviewRelationConflict, match='foreign local identity'):
        recovery.restore(conn, data)
    assert {table: fixtures.records(conn, table) for table in TABLES} == before
    assert sync.sync_state(conn)['cursor'] == 8
    sync.set_identity(conn, 'default', 'home')
    recovery.restore(conn, data)
    assert sync.sync_state(conn)['cursor'] == 8


@pytest.mark.parametrize('mutation', ['older', 'binding', 'seal', 'equal_version'])
def test_coverage_observation_refuses_conflict_before_consuming_pending(conn, mutation):
    from hermes_cli import kanban_review_relation_recovery as recovery
    from hermes_cli import kanban_review_relation_sync as reviews
    seed(conn)
    coverage = recovery.Coverage(conn)
    before = dict(coverage.pending)
    row = fixtures.records(conn, TABLES[2])[0]
    bad = dict(row)
    if mutation == 'older':
        bad['version'] -= 1
    elif mutation == 'binding':
        bad['run_uid'] = 'different-run'
    elif mutation == 'seal':
        bad['completion_event_uid'] = 'different-event'
    else:
        bad['hlc'] = 'different-clock'
    # Direct coverage boundary: normal apply's independent guards would mask it.
    with pytest.raises(reviews.ReviewRelationConflict, match='conflicts with retained evidence'):
        coverage.observe(conn, TABLES[2], [bad])
    assert coverage.pending == before
    coverage.observe(conn, TABLES[2], [row])
    assert (TABLES[2], row['uid']) not in coverage.pending
    assert fixtures.records(conn, TABLES[2]) == [row]
    assert sync.sync_state(conn)['cursor'] == 8


def test_sticky_review_unfreeze_survives_an_existing_stop_done_marker(home, monkeypatch):
    from hermes_cli import kanban_review_relation_recovery as recovery
    from hermes_cli import kanban_sync_replica_unfreeze as unfreeze
    from hermes_cli import kanban_sync_closure_backfill, kanban_sync_attachments
    path = client.shadow_path('default')
    db = client.open_shadow('default', 'home')
    seed(db)
    recovery.save(db, path, 'default', stop_unfreeze=True)
    unfreeze.finish(path)
    assert not unfreeze.needed(db, path)
    db.close()
    path.unlink()
    hub, _ = canonical()
    original = hub.snapshot_page
    observed = []

    def page(*args, **kwargs):
        # A completed older stop marker must not mask the review checkpoint's
        # unfinished stop recovery. Re-establish intent before snapshot I/O.
        assert unfreeze._pending(path).exists()
        observed.append(True)
        return original(*args, **kwargs)

    hub.snapshot_page = page
    hub.changes = lambda *args: pytest.fail('unfinished review rebuild must snapshot')
    monkeypatch.setattr(kanban_sync_closure_backfill, 'backfill', lambda *a: {})
    monkeypatch.setattr(kanban_sync_attachments, 'transfer_pending', lambda *a: None)
    with client._pulled_replica('default', hub, 'home') as (db, _, rebuilt):
        assert rebuilt and sync.sync_state(db)['cursor'] == 20
        assert fixtures.records(db, TABLES[2])[0]['outcome'] == 'approve'
    assert observed
    assert not unfreeze._pending(path).exists()
    assert recovery.load(path, 'default') is None


def test_real_quarantine_hold_survives_independent_checkpoint_restore(conn, home):
    from hermes_cli import kanban_review_relation_recovery as recovery
    from hermes_cli import kanban_containment_connections as connections
    from hermes_cli import kanban_db as kb
    from hermes_cli import kanban_db_connect as kbc
    from hermes_cli import kanban_sync_quarantine as quarantine
    from tests.hermes_cli import test_kanban_receipt_quarantine_safety as safety
    target, child, _, _, _ = safety.conflict(conn)
    fixtures.apply(conn, *(fixtures.change(table, task_id=target) for table in TABLES), cursor=7)
    fixtures.apply(conn, fixtures.change(TABLES[2], task_id=target, version=2, outcome='approve',
                                        completion_event_uid='done', closed_at=3), cursor=8)
    path = home / 'recover-held.db'
    recovery.save(conn, path, 'fixture', stop_unfreeze=False)
    quarantine.save_rebuild(conn, path)
    rebuilt = kbc.connect(path)
    sync.set_identity(rebuilt, 'fixture', 'worker')
    try:
        quarantine.restore(rebuilt, quarantine.load_rebuild(path), path)
        recovery.restore(rebuilt, recovery.load(path, 'fixture'))
        assert connections.held(rebuilt, target)
        assert connections.held(rebuilt, child)
        assert kb.claim_task(rebuilt, target) is None
        assert fixtures.records(rebuilt, TABLES[2])[0]['outcome'] == 'approve'
        assert sync.sync_state(rebuilt)['cursor'] == 0
        assert rebuilt.execute('SELECT count(*) FROM task_runs').fetchone()[0] == 0
        assert rebuilt.execute('SELECT count(*) FROM kanban_sync_outbox').fetchone()[0] == 0
        assert recovery.load(path, 'fixture') is not None
    finally:
        rebuilt.close()
