"""Canonical lifetime review rows are pull-only evidence, never local approval.

SQLite/native apply tests; transport fixtures do not authenticate review verdicts.
"""
from __future__ import annotations


import sqlite3
from types import SimpleNamespace

import pytest

from hermes_cli import kanban_db_connect as kbc
from hermes_cli import kanban_db_sync as sync
from hermes_cli import kanban_sync_client as client
from tests.hermes_cli import kanban_sync_support as support

TABLES = ('kanban_review_identities', 'kanban_review_requests', 'kanban_review_attempts')


@pytest.fixture
def home(tmp_path, monkeypatch):
    return support.kanban_home(tmp_path, monkeypatch)


@pytest.fixture
def conn(home):
    support.write_sync_config(home, True)
    db = kbc.connect(home / 'kanban.db')
    client.ensure_identity(db, 'default', 'home')
    try:
        yield db
    finally:
        db.close()


def row(table, *, version=1, **updates):
    common = dict(uid='identity', task_id='t_review', seq=1, version=version,
                  updated_at=123, hlc='h', origin_gateway='home', deleted_at=None)
    fields = {
        TABLES[0]: dict(tenant='hermes', board_authority='default', artifact_kind='pull_request',
                       canonical_artifact_id='repo-node#1', contract_family='exact-head-independent-v1', contract_version=1),
        TABLES[1]: dict(uid='request', identity_uid='identity', revision_digest='a' * 40,
                       scope_digest='b' * 64, brief_digest='c' * 64, brief_json='{}',
                       requesting_owner_json='{}', maker_custody_json='{}', requested_url='https://example.invalid/pr/1',
                       receipt_uid='receipt', predecessor_uid=None, supersedes_uid=None,
                       creation_event_uid='created', created_at=1),
        TABLES[2]: dict(uid='attempt', request_uid='request', run_uid='run', session_id='session',
                       gateway='worker', profile='default', brief_digest='c' * 64,
                       created_at=2, outcome=None, completion_event_uid=None, closed_at=None),
    }[table]
    return common | fields | updates


def change(table, *, version=1, op='upsert', **updates):
    fields = row(table, version=version, **updates)
    return sync.RemoteChange(seq=version, table=table, uid=fields['uid'], op=op,
                             fields=fields, version=version, hlc='h', origin_gateway='home')


def apply(conn, *changes, cursor=1):
    return sync.apply_remote_changes(conn, list(changes), new_cursor=cursor, observers=False)


def records(conn, table):
    return [dict(r) for r in conn.execute(f'SELECT * FROM {table} ORDER BY uid')]


@pytest.mark.parametrize('table', TABLES)
def test_alternate_unique_collision_is_typed_and_atomic(conn, table):
    from hermes_cli import kanban_review_relation_sync as reviews
    apply(conn, change(table), cursor=8)
    before = records(conn, table)
    # A distinct UID retains an alternate unique key from the canonical row.
    with pytest.raises(reviews.ReviewRelationConflict, match='unique'):
        apply(conn, change(table, uid='other'), cursor=500)
    assert records(conn, table) == before
    assert sync.sync_state(conn)['cursor'] == 8
    # The valid distinct-key control can still advance this board.
    updates = {'uid': 'other', 'task_id': 'other-task', 'canonical_artifact_id': 'repo-node#2'}
    if table == TABLES[1]:
        updates = dict(uid='other', receipt_uid='other-receipt', creation_event_uid='other-created',
                       revision_digest='d' * 40)
    elif table == TABLES[2]:
        updates = dict(uid='other', run_uid='other-run')
    assert apply(conn, change(table, **updates), cursor=9).applied == 1


def test_schema_enabled_reopen_off_and_no_upload_inventory(conn, home):
    for table in TABLES:
        assert records(conn, table) == []
        assert table not in sync.SYNCED_TABLES
        assert table not in client.IMPORT_ORDER
    apply(conn, change(TABLES[0]))
    before = records(conn, TABLES[0])
    assert conn.execute('SELECT count(*) FROM kanban_sync_outbox').fetchone()[0] == 0
    conn.close()
    reopened = kbc.connect(home / 'kanban.db')
    try:
        assert records(reopened, TABLES[0]) == before
        sync.set_mode(reopened, 'off')
        with pytest.raises(RuntimeError, match='not enabled'):
            apply(reopened, change(TABLES[1]))
        assert records(reopened, TABLES[0]) == before
    finally:
        reopened.close()


def test_fresh_unsynced_has_no_review_schema(home):
    support.write_sync_config(home, False)
    db = kbc.connect(home / 'off.db')
    try:
        assert not db.execute("SELECT 1 FROM sqlite_master WHERE name=?", (TABLES[0],)).fetchone()
    finally:
        db.close()


@pytest.mark.parametrize('mode', ['primary', 'shadow'])
def test_out_of_order_pages_portable_uids_no_synthetic_runs(conn, mode):
    sync.set_mode(conn, mode)
    for i, table in enumerate(reversed(TABLES), 1):
        assert apply(conn, change(table), cursor=i).applied == 1
    assert conn.execute('SELECT count(*) FROM task_runs').fetchone()[0] == 0
    assert conn.execute('SELECT count(*) FROM tasks').fetchone()[0] == 0
    assert records(conn, TABLES[2])[0]['request_uid'] == 'request'
    assert conn.execute('SELECT count(*) FROM kanban_sync_outbox').fetchone()[0] == 0


def test_newer_envelope_rehome_and_one_way_complete_seal(conn):
    apply(conn, change(TABLES[2]))
    apply(conn, change(TABLES[2], version=2, outcome='approve', completion_event_uid='done', closed_at=3), cursor=2)
    final = records(conn, TABLES[2])[0]
    # The executing gateway is historical binding; origin_gateway is a mutable sync envelope.
    apply(conn, change(TABLES[2], version=3, outcome='approve', completion_event_uid='done', closed_at=3,
                       origin_gateway='renamed-home', seq=3), cursor=3)
    assert records(conn, TABLES[2])[0]['gateway'] == 'worker'
    assert records(conn, TABLES[2])[0]['origin_gateway'] == 'renamed-home'
    assert apply(conn, change(TABLES[2]), cursor=4).skipped == 1
    assert records(conn, TABLES[2])[0]['outcome'] == final['outcome']
    with pytest.raises(ValueError, match='immutable'):
        apply(conn, change(TABLES[2], version=4), cursor=5)
    assert sync.sync_state(conn)['cursor'] == 4


@pytest.mark.parametrize('updates', [dict(identity_uid='foreign'), dict(brief_json='{'),
                                    dict(revision_digest='short'), dict(task_id=''), dict(deleted_at=10),
                                    dict(version=True), dict(scope_digest=23), dict(maker_custody_json='[]')])
def test_bad_row_rolls_back_whole_page_and_cursor(conn, updates):
    bad = change(TABLES[1])
    bad.fields.update(updates)
    with pytest.raises((ValueError, sqlite3.IntegrityError)):
        # Unknown identity is legal for arrival order; a known identity must agree on task.
        if updates == dict(identity_uid='foreign'):
            apply(conn, change(TABLES[0], uid='foreign', task_id='t_other'))
        apply(conn, change(TABLES[0]), bad, cursor=20)
    assert not records(conn, TABLES[1])
    assert sync.sync_state(conn)['cursor'] != 20


def test_binding_conflict_even_in_stale_row_and_equal_version_conflict(conn):
    apply(conn, change(TABLES[0], version=3))
    for version in (2, 3, 4):
        with pytest.raises(ValueError, match='immutable|conflict'):
            apply(conn, change(TABLES[0], version=version, canonical_artifact_id='other#1'), cursor=4)
    assert sync.sync_state(conn)['cursor'] == 1


def test_late_identity_checks_already_mirrored_request(conn):
    apply(conn, change(TABLES[1], task_id='t_wrong'))
    with pytest.raises(ValueError, match='binding'):
        apply(conn, change(TABLES[0]), cursor=2)
    assert not records(conn, TABLES[0])
    assert sync.sync_state(conn)['cursor'] == 1


def test_no_generic_writes_or_delete_and_replace_alternate_collision(conn):
    apply(conn, change(TABLES[0]))
    original = records(conn, TABLES[0])
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute(f"UPDATE {TABLES[0]} SET origin_gateway='spoof'")
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute(f'DELETE FROM {TABLES[0]}')
    with pytest.raises(ValueError, match='delete'):
        apply(conn, change(TABLES[0], op='delete'), cursor=2)
    with kbc.write_txn(conn):
        conn.execute('UPDATE kanban_sync_state SET applying=1')
        keys = list(original[0])
        values = original[0] | dict(uid='new-identity')
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(f"INSERT OR REPLACE INTO {TABLES[0]} ({','.join(keys)}) VALUES ({','.join('?' for _ in keys)})",
                         [values[k] for k in keys])
        conn.execute('UPDATE kanban_sync_state SET applying=0')
    assert records(conn, TABLES[0]) == original


def test_feed_adapt_does_not_drop_review_rows_and_malformed_page_keeps_cursor(conn):
    raw = dict(seq=1, table=TABLES[0], uid='identity', op='upsert', fields=row(TABLES[0]), hlc='h', origin_gateway='home')
    assert client.adapt(raw) is not None
    pages = [dict(changes=[raw], next=1, more=False)]
    hub = SimpleNamespace(changes=lambda board, cursor: pages[0])
    # Use the actual pull network seam without lease/push side effects.
    from hermes_cli import kanban_awaited_card_wake as acw
    # The production page adapter calls hub.changes directly.
    assert acw is not None
    result = client.pull(conn, hub, 'default', observers=False)
    assert int(result) == 1
    assert len(records(conn, TABLES[0])) == 1
    bad = dict(raw, uid='bad', fields=row(TABLES[0], uid='bad', task_id=''))
    pages[0] = dict(changes=[bad], next=2, more=False)
    with pytest.raises(ValueError):
        client.pull(conn, hub, 'default', observers=False)
    assert sync.sync_state(conn)['cursor'] == 1


def snapshot_hub(*, advertised=True, broken=None):
    calls = []

    def page(board, table, after=''):
        calls.append((table, after))
        rows = [row(table)] if table in TABLES else []
        result = dict(table=table, rows=rows, head=20, next=None, more=False)
        if advertised:
            result['review_relations_v1'] = list(TABLES)
        if table == TABLES[1] and broken:
            result.update(broken)
        return result

    return SimpleNamespace(snapshot_page=page), calls


def test_snapshot_and_feed_parity_with_separate_pull_inventory(conn):
    hub, calls = snapshot_hub()
    assert client.resync(conn, hub, 'default', observers=False) == 3
    assert sync.sync_state(conn)['cursor'] == 20
    assert [table for table, _ in calls if table in TABLES] == list(TABLES)
    for table in TABLES:
        assert records(conn, table)[0] == row(table)
    assert conn.execute('SELECT count(*) FROM kanban_sync_outbox').fetchone()[0] == 0


def test_snapshot_old_board_legacy_only_and_preserves_known_obligations(conn):
    hub, calls = snapshot_hub(advertised=False)
    client.resync(conn, hub, 'default', observers=False)
    assert not any(table in TABLES for table, _ in calls)
    apply(conn, change(TABLES[0]), cursor=21)
    before = records(conn, TABLES[0])
    with pytest.raises(client.SyncUnavailable, match='retained'):
        client.resync(conn, hub, 'default', observers=False)
    assert records(conn, TABLES[0]) == before
    assert sync.sync_state(conn)['cursor'] == 21


@pytest.mark.parametrize('broken', [dict(table='tasks'), dict(rows=None), dict(more=1),
                                   dict(more=True, next=''), dict(review_relations_v1=[]),
                                   dict(review_relations_v1=None), dict(head=True)])
def test_failed_review_snapshot_does_not_certify_cursor(conn, broken):
    apply(conn, change(TABLES[0]), cursor=7)
    hub, _ = snapshot_hub(broken=broken)
    with pytest.raises(ValueError):
        client.resync(conn, hub, 'default', observers=False)
    assert sync.sync_state(conn)['cursor'] == 7
    assert records(conn, TABLES[0])[0] == row(TABLES[0])


def test_partition_retains_review_rows_before_tasks_without_importing_foreign_cards(conn):
    ch = change(TABLES[1])
    assert client.own_partition(conn, [ch], 'home') == [ch]
    assert not conn.execute('SELECT 1 FROM tasks').fetchone()


def test_paged_snapshot_relation_inventory_and_opaque_event_cursor(conn):
    hub, calls = snapshot_hub()
    original = hub.snapshot_page

    def page(board, table, after=''):
        result = original(board, table, after)
        if table == TABLES[0] and not after:
            result.update(more=True, next='identity')
        elif table == TABLES[0]:
            result.update(rows=[row(table, uid='identity-z', task_id='t_z', canonical_artifact_id='repo-node#2')])
        if table == 'task_events' and not after:
            result.update(more=True, next='ord:123')
        return result

    hub.snapshot_page = page
    assert client.resync(conn, hub, 'default', observers=False) == 4
    assert (TABLES[0], 'identity') in calls
    assert ('task_events', 'ord:123') in calls
    assert len(records(conn, TABLES[0])) == 2


def test_stale_contradictory_terminal_seal_not_hidden_by_version(conn):
    apply(conn, change(TABLES[2], version=3, outcome='approve', completion_event_uid='done', closed_at=3))
    with pytest.raises(ValueError, match='immutable'):
        apply(conn, change(TABLES[2], version=2, outcome='request_changes', completion_event_uid='rejected', closed_at=2), cursor=10)
    assert sync.sync_state(conn)['cursor'] == 1


@pytest.mark.parametrize('fields', [None, {}, dict(version='bad'), row(TABLES[0], tenant='\ud800')])
def test_bad_feed_envelope_has_typed_refusal(fields):
    from hermes_cli.kanban_review_relation_sync import ReviewRelationConflict
    with pytest.raises(ReviewRelationConflict):
        client.adapt(dict(seq=1, table=TABLES[0], uid='identity', op='upsert', fields=fields))


def test_rebuild_presence_survives_native_reopen(conn, home):
    from hermes_cli.kanban_review_relation_sync import retained
    assert not retained(conn)
    apply(conn, change(TABLES[1]))
    assert retained(conn)
    conn.close()
    reopened = kbc.connect(home / 'kanban.db')
    try:
        assert retained(reopened)
    finally:
        reopened.close()


@pytest.mark.parametrize('updates', [dict(artifact_kind='unknown'), dict(contract_family='other'),
                                    dict(contract_version=2)])
def test_each_contract_discriminator_refuses_independently(conn, updates):
    from hermes_cli import kanban_review_relation_sync as reviews
    with pytest.raises(reviews.ReviewRelationConflict, match='unsupported contract'):
        apply(conn, change(TABLES[0], **updates), cursor=12)
    assert not records(conn, TABLES[0])
    assert sync.sync_state(conn)['cursor'] != 12
    assert apply(conn, change(TABLES[0]), cursor=13).applied == 1


@pytest.mark.parametrize('skew', ['uid', 'version', 'zero'])
def test_envelope_disagreement_is_not_repaired_or_accepted(conn, skew):
    from dataclasses import replace
    from hermes_cli import kanban_review_relation_sync as reviews
    ch = change(TABLES[0], version=0 if skew == 'zero' else 1)
    if skew == 'uid':
        ch = replace(ch, uid='other')
    elif skew == 'version':
        ch = replace(ch, version=2)
    with pytest.raises(reviews.ReviewRelationConflict, match='envelope identity'):
        apply(conn, ch, cursor=12)
    assert not records(conn, TABLES[0])
    assert sync.sync_state(conn)['cursor'] != 12


@pytest.mark.parametrize('updates', [dict(outcome='approve'), dict(completion_event_uid='done'),
                                    dict(closed_at=3)])
def test_partial_seal_refuses_before_materialization(conn, updates):
    from hermes_cli import kanban_review_relation_sync as reviews
    with pytest.raises(reviews.ReviewRelationConflict, match='incomplete terminal seal'):
        apply(conn, change(TABLES[2], **updates), cursor=12)
    assert not records(conn, TABLES[2])
    assert sync.sync_state(conn)['cursor'] != 12


@pytest.mark.parametrize('table,updates', [(TABLES[1], dict(task_id='foreign')),
                                         (TABLES[2], dict(task_id='foreign')),
                                         (TABLES[2], dict(brief_digest='d' * 64))])
def test_existing_parent_rejects_each_child_binding(conn, table, updates):
    from hermes_cli import kanban_review_relation_sync as reviews
    parent = TABLES[TABLES.index(table) - 1]
    apply(conn, change(parent), cursor=7)
    with pytest.raises(reviews.ReviewRelationConflict, match='cross-row binding'):
        apply(conn, change(table, **updates), cursor=12)
    assert not records(conn, table)
    assert sync.sync_state(conn)['cursor'] == 7
    assert apply(conn, change(table), cursor=13).applied == 1


def test_equal_version_envelope_conflict_cannot_be_silently_skipped(conn):
    from hermes_cli import kanban_review_relation_sync as reviews
    apply(conn, change(TABLES[0]), cursor=7)
    before = records(conn, TABLES[0])
    with pytest.raises(reviews.ReviewRelationConflict, match='equal-version conflict'):
        apply(conn, change(TABLES[0], hlc='changed'), cursor=12)
    assert records(conn, TABLES[0]) == before
    assert sync.sync_state(conn)['cursor'] == 7


def test_newer_unsealed_row_cannot_erase_terminal_seal(conn):
    from hermes_cli import kanban_review_relation_sync as reviews
    apply(conn, change(TABLES[2], outcome='approve', completion_event_uid='done', closed_at=3), cursor=7)
    before = records(conn, TABLES[2])
    with pytest.raises(reviews.ReviewRelationConflict, match='immutable terminal seal'):
        apply(conn, change(TABLES[2], version=2), cursor=12)
    assert records(conn, TABLES[2]) == before
    assert sync.sync_state(conn)['cursor'] == 7


@pytest.mark.parametrize('table', TABLES)
@pytest.mark.parametrize('operation', ['binding', 'delete', 'tombstone'])
def test_sql_guards_with_applying_enabled_cannot_be_masked_by_pull_fence(conn, table, operation):
    apply(conn, change(table), cursor=7)
    before = records(conn, table)
    with kbc.write_txn(conn):
        conn.execute('UPDATE kanban_sync_state SET applying=1')
        # Healthy mutable envelope control proves the pull fence is not firing.
        conn.execute(f"UPDATE {table} SET origin_gateway='new-home'")
        with pytest.raises(sqlite3.IntegrityError, match='review relation immutable'):
            if operation == 'delete':
                conn.execute(f'DELETE FROM {table}')
            elif operation == 'binding':
                conn.execute(f"UPDATE {table} SET task_id='foreign'")
            else:
                conn.execute(f'UPDATE {table} SET deleted_at=10')
        conn.execute('UPDATE kanban_sync_state SET applying=0')
    assert records(conn, table) == [before[0] | dict(origin_gateway='new-home')]
    assert sync.sync_state(conn)['cursor'] == 7


def test_malformed_review_is_per_board_failure_not_watcher_failure(conn, home, monkeypatch):
    from hermes_cli.kanban_review_relation_sync import ReviewRelationConflict
    from tests.hermes_cli.kanban_sync_fake_board import FakeService
    svc = FakeService()
    hub = svc.hub('home')
    seen = []

    def round_one(slug, path, supplied_hub, gateway):
        seen.append(slug)
        if slug == 'bad':
            apply(conn, change(TABLES[1], brief_json='{'), cursor=10)
        return client.RoundResult(board=slug, mode='shadow')

    monkeypatch.setattr(client, 'sync_board', round_one)
    results = client.sync_all_once(hub, boards=[('bad', home / 'bad.db'), ('healthy', home / 'healthy.db')])
    assert seen == ['bad', 'healthy']
    assert 'ReviewRelationConflict' in results[0].error
    assert results[1].error is None
    assert not records(conn, TABLES[1])
    assert sync.sync_state(conn)['cursor'] != 10
    assert issubclass(ReviewRelationConflict, ValueError)
    seen.clear()
    second = client.sync_all_once(hub, boards=[('bad', home / 'bad.db'), ('healthy', home / 'healthy.db')])
    assert seen == ['healthy']
    assert 'ReviewRelationConflict' in second[0].error
    client.refusal.cleared('bad')


def test_snapshot_midpass_capability_upgrade_cannot_certify_missing_inventory(conn):
    hub, _ = snapshot_hub(advertised=False)
    original = hub.snapshot_page

    def page(board, table, after=''):
        result = original(board, table, after)
        if table != 'tasks':
            result['review_relations_v1'] = list(TABLES)
        return result

    hub.snapshot_page = page
    with pytest.raises(ValueError, match='inventory'):
        client.resync(conn, hub, 'default', observers=False)
    assert sync.sync_state(conn)['cursor'] != 20


@pytest.mark.parametrize('updates', [dict(version=2 ** 70), dict(closed_at=2 ** 70, outcome='approve', completion_event_uid='done'),
                                    dict(brief_digest='c' * 64, maker_custody_json='{"x":NaN}')])
def test_bad_integer_and_non_json_constants_fail_as_typed_conflict(conn, updates):
    from hermes_cli.kanban_review_relation_sync import ReviewRelationConflict
    table = TABLES[1] if 'maker_custody_json' in updates else TABLES[2]
    with pytest.raises(ReviewRelationConflict):
        apply(conn, change(table, **updates), cursor=20)
    assert not records(conn, table)
    assert sync.sync_state(conn)['cursor'] != 20


def test_real_replica_rebuild_preserves_checkpoint_when_old_board_cannot_recover(home, monkeypatch):
    from hermes_cli import kanban_review_relation_recovery as recovery
    support.write_sync_config(home, True)
    db = client.open_shadow('default', 'home')
    path = client.shadow_path('default')
    try:
        apply(db, change(TABLES[1]))
    finally:
        db.close()

    def below_floor(*args, **kwargs):
        raise client.Resync('test floor')

    monkeypatch.setattr(client, 'pull', below_floor)
    hub, _ = snapshot_hub(advertised=False)
    with pytest.raises(client.SyncUnavailable, match='retained'):
        with client._pulled_replica('default', hub, 'home'):
            pytest.fail('no successful rebuild')
    assert recovery.load(path, 'default') is not None
    reopened = client.open_shadow('default', 'home')
    try:
        assert records(reopened, TABLES[1])[0] == row(TABLES[1])
        assert sync.sync_state(reopened)['cursor'] == 0
    finally:
        reopened.close()
