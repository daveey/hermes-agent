"""Composed replica rebuild custody with complete valid transport controls.

The pending apply result is staged through the real writer API; scheduling is an
explicit consumer seam, not authenticated Board dispatch or approval evidence.
"""
from __future__ import annotations

import pytest

from hermes_cli import kanban_db_sync as sync
from hermes_cli import kanban_review_relation_recovery as recovery
from hermes_cli import kanban_sync_apply_receipts as receipts
from hermes_cli import kanban_sync_client as client
from tests.hermes_cli import test_kanban_review_relation_recovery as helpers

home = helpers.home


def transport(monkeypatch):
    from hermes_cli import kanban_sync_attachments, kanban_sync_closure_backfill
    hub, snapshots = helpers.canonical()
    feeds = []

    def changes(board, cursor, *args, **kwargs):
        feeds.append((board, cursor))
        return dict(changes=[], next=cursor, head=cursor, more=False)

    hub.changes = changes
    # Unrelated transport only. Actual pull, snapshot, recovery and receipt code run.
    monkeypatch.setattr(kanban_sync_closure_backfill, 'backfill', lambda *a: {})
    monkeypatch.setattr(kanban_sync_attachments, 'transfer_pending', lambda *a: None)
    return hub, snapshots, feeds


def checkpoint():
    path = client.shadow_path('default')
    db = client.open_shadow('default', 'home')
    helpers.seed(db)
    recovery.save(db, path, 'default', stop_unfreeze=False)
    expected = recovery.rows(db)
    db.close()
    return path, expected


def test_pending_review_requires_snapshot_even_with_valid_idle_feed(home, monkeypatch):
    path, expected = checkpoint()
    hub, snapshots, feeds = transport(monkeypatch)
    with client._pulled_replica('default', hub, 'home') as (db, _, rebuilt):
        assert rebuilt
        assert sync.sync_state(db)['cursor'] == 20
        assert recovery.rows(db) == expected
    assert snapshots
    assert feeds == []
    assert recovery.load(path, 'default') is None


def test_rebuild_retains_apply_result_until_consumer_and_preserves_review(home, monkeypatch):
    from hermes_cli import kanban_awaited_card_wake as acw
    from hermes_cli.kanban_db_connect import write_txn

    path, expected = checkpoint()
    db = client.open_shadow('default', 'home')
    receipts.ensure(db)
    changed = {'t_0000000000000000': 'done'}
    with receipts.staging(observers=False, board='default'), write_txn(db):
        receipts.stage(db, sync.ApplyResult(cursor=8, status_changed=changed))
    assert receipts.pending(db)
    db.close()
    hub, snapshots, feeds = transport(monkeypatch)
    before = recovery.marker(path).read_bytes()
    with pytest.raises(RuntimeError, match='retain pending apply-result custody'):
        with client._pulled_replica('default', hub, 'home'):
            pytest.fail('unconsumed receipt cannot be destroyed by rebuild')
    assert path.exists()
    assert snapshots == []
    assert feeds == []
    assert recovery.marker(path).read_bytes() == before
    db = client.open_shadow('default', 'home')
    assert receipts.pending(db)
    assert recovery.rows(db) == expected
    assert sync.sync_state(db)['cursor'] == 8
    delivered = []
    monkeypatch.setattr(acw, '_expedite', lambda target, statuses, *a, **kw: delivered.append(statuses))
    try:
        with receipts.delivery_target(db):
            with client._pulled_replica('default', hub, 'home') as (rebuilt_db, _, rebuilt):
                assert rebuilt
                assert sync.sync_state(rebuilt_db)['cursor'] == 20
                assert recovery.rows(rebuilt_db) == expected
                assert not receipts.pending(rebuilt_db)
        assert delivered == [changed]
        assert snapshots
        assert feeds == []
        assert recovery.load(path, 'default') is None
    finally:
        db.close()
