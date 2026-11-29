"""Request snapshot custody and exact ordered predicate/error parity."""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from hermes_cli import kanban_containment_canonical as canonical
from hermes_cli import kanban_containment_requests as requests
from hermes_cli import kanban_db_sync as sync
from hermes_cli import kanban_delivery_snapshot as snapshots
from tests.hermes_cli import kanban_sync_support as support


@pytest.fixture
def conn(tmp_path, monkeypatch):
    home = support.kanban_home(tmp_path, monkeypatch)
    generator = support.synced_conn(home)
    db = next(generator)
    sync.set_identity(db, 'fixture', 'worker')
    canonical._schema(db)
    try:
        yield db
    finally:
        generator.close()


def put(conn, raw, *, key='request', board='fixture', gateway='worker', confirmed=0):
    conn.execute('INSERT INTO containment_delivery(request_uid,board,gateway,op_json,confirmed) VALUES (?,?,?,?,?)',
                 (key, board, gateway, raw, confirmed))


def op(**values):
    return json.dumps(dict(op='contain', task='target', event_uid='stop', **values))


def answer(conn, task='target', known=None):
    try:
        return requests.pending(conn, task, set() if known is None else known)
    except (TypeError, RecursionError) as exc:
        return type(exc)


@pytest.mark.parametrize('raws,task,known', [
    ([op()], 'target', set()),
    ([op()], 'target', {'stop'}),
    ([op()], 'unrelated', set()),
    (['{invalid'], 'target', set()),
    (['null'], 'target', set()),
    (['[]'], 'target', set()),
    (['{"op":"contain","task":"target"}'], 'target', {None}),
    (['{"op":"contain","task":"target","event_uid":[]}'], 'target', set()),
    (['{"op":"contain","task":"target","event_uid":{}}'], 'unrelated', set()),
    (['{"op":"contain","task":"target","event_uid":[]}', '{invalid'], 'target', set()),
    (['{invalid', '{"op":"contain","task":"target","event_uid":[]}'], 'target', set()),
    ([op(), '{"op":"contain","task":"target","event_uid":[]}'], 'target', set()),
    (['{"op":"resume_contained","op":"contain","task":"else","task":"target","event_uid":"stop"}'], 'target', set()),
    (['{"op":"contain","op":"resume_contained","task":"target"}'], 'target', set()),
    (['{"op":"contain","task":"t\\u00e9","event_uid":"stop"}'], 'té', set()),
    (['{"op":"resume_contained","n":NaN}'], 'target', set()),
    (['{"op":"resume_contained","n":' + '1'*5000 + '}'], 'target', set()),
])
def test_ordered_predicate_and_errors_match_original(conn, raws, task, known):
    for i, raw in enumerate(raws):
        put(conn, raw, key=str(i))
    expected = answer(conn, task, known)
    with snapshots.page_snapshot(conn, enabled=True):
        conn.execute('BEGIN IMMEDIATE')
        try:
            assert snapshots.operations(conn) is not None
            assert answer(conn, task, known) == expected
        finally:
            conn.rollback()
    assert snapshots.operations(conn) is None
    assert snapshots._SNAPSHOT.get() is None


def test_coordinates_refusals_and_current_known_stops(conn):
    for i, coords in enumerate([dict(board='foreign'), dict(gateway='foreign'), dict(confirmed=-1)]):
        put(conn, '{invalid', key=str(i), **coords)
    put(conn, op(), key='real')
    with snapshots.page_snapshot(conn, enabled=True):
        conn.execute('BEGIN IMMEDIATE')
        try:
            assert not answer(conn, known={'stop'})
            assert answer(conn, known=set())
            assert not answer(conn, task='related-other-task')
        finally:
            conn.rollback()


@pytest.mark.parametrize('mutation', ['insert', 'update', 'delete'])
@pytest.mark.parametrize('when', ['before_writer', 'inside_writer', 'foreign_before_writer'])
def test_mutations_invalidate_and_rollback_restores(conn, mutation, when):
    put(conn, '{invalid')
    with snapshots.page_snapshot(conn, enabled=True):
        assert snapshots._SNAPSHOT.get() is not None
        other = None
        db = conn
        if when == 'foreign_before_writer':
            from hermes_cli import kanban_db_connect as kbc
            path = conn.execute('PRAGMA database_list').fetchone()[2]
            other = kbc.connect(Path(path))
            db = other
        if when == 'inside_writer':
            conn.execute('BEGIN IMMEDIATE')
        try:
            if mutation == 'insert':
                put(db, op(), key='second')
            elif mutation == 'update':
                db.execute("UPDATE containment_delivery SET op_json='{}'")
            else:
                db.execute('DELETE FROM containment_delivery')
            if not conn.in_transaction:
                conn.execute('BEGIN IMMEDIATE')
            assert snapshots.operations(conn) is None
            assert answer(conn) == (mutation == 'insert')
        finally:
            conn.rollback()
            if other is not None:
                other.close()
        if when == 'inside_writer':
            conn.execute('BEGIN IMMEDIATE')
            try:
                assert snapshots.operations(conn) is not None
                assert answer(conn)
            finally:
                conn.rollback()


@pytest.mark.parametrize('mutation', [
    'DROP TRIGGER kanban_delivery_revision_insert',
    'DELETE FROM kanban_delivery_revision',
    "UPDATE kanban_delivery_revision SET revision='broken'",
    'UPDATE kanban_delivery_revision SET revision=9223372036854775807',
    'DROP TABLE kanban_delivery_revision',
    "UPDATE kanban_sync_state SET gateway_id='foreign'",
    "UPDATE kanban_sync_state SET board_id='foreign'",
    'DELETE FROM kanban_sync_state',
    'CREATE TEMP TABLE containment_delivery(request_uid,board,gateway,op_json,confirmed)',
    'CREATE TEMP TABLE kanban_delivery_revision(id,revision)',
    'CREATE TEMP TABLE kanban_sync_state(board_id,gateway_id)',
    "ATTACH DATABASE ':memory:' AS unrelated",
])
def test_invalid_tokens_fall_back(conn, mutation):
    put(conn, op())
    with snapshots.page_snapshot(conn, enabled=True):
        conn.execute(mutation)
        conn.execute('BEGIN IMMEDIATE')
        try:
            assert snapshots.operations(conn) is None
        finally:
            conn.rollback()


def test_schema_replacement_with_same_counter_is_not_same_token(conn):
    put(conn, op())
    with snapshots.page_snapshot(conn, enabled=True):
        revision = conn.execute('SELECT revision FROM kanban_delivery_revision').fetchone()[0]
        conn.execute('DROP TABLE kanban_delivery_revision')
        assert snapshots._install(conn)
        conn.execute('UPDATE kanban_delivery_revision SET revision=?', (revision,))
        conn.execute('BEGIN IMMEDIATE')
        try:
            assert snapshots.operations(conn) is None
        finally:
            conn.rollback()


def test_missing_or_altered_trigger_is_repaired_before_snapshot(conn):
    put(conn, op())
    assert snapshots._install(conn)
    conn.execute('DROP TRIGGER kanban_delivery_revision_insert')
    conn.execute('CREATE TRIGGER kanban_delivery_revision_insert AFTER INSERT ON containment_delivery BEGIN SELECT 1; END')
    with snapshots.page_snapshot(conn, enabled=True):
        conn.execute('BEGIN IMMEDIATE')
        try:
            assert snapshots.operations(conn) is not None
            put(conn, '{invalid', key='new')
            assert snapshots.operations(conn) is None
        finally:
            conn.rollback()


def test_unknown_decode_exception_is_not_eager(conn, monkeypatch):
    put(conn, op())
    put(conn, '"decoder-error"', key='deep')
    original = json.loads

    def decode(raw):
        if raw == '"decoder-error"':
            raise RecursionError('decoder resource limit')
        return original(raw)

    monkeypatch.setattr(json, 'loads', decode)
    assert answer(conn)
    with snapshots.page_snapshot(conn, enabled=True):
        conn.execute('BEGIN IMMEDIATE')
        try:
            assert snapshots.operations(conn) is None
            assert answer(conn)
        finally:
            conn.rollback()


@pytest.mark.parametrize('operation', ['insert', 'update', 'delete'])
def test_trigger_removed_between_install_verification_and_capture(conn, monkeypatch, operation):
    from hermes_cli import kanban_db_connect as kbc
    other = kbc.connect(Path(conn.execute('PRAGMA database_list').fetchone()[2]))
    put(conn, op())
    original = snapshots._install

    def raced(db):
        result = original(db)
        other.execute(f'DROP TRIGGER kanban_delivery_revision_{operation}')
        return result

    monkeypatch.setattr(snapshots, '_install', raced)
    try:
        with snapshots.page_snapshot(conn, enabled=True):
            assert snapshots._SNAPSHOT.get() is None
            if operation == 'insert':
                put(other, '{invalid', key='later')
            elif operation == 'update':
                other.execute("UPDATE containment_delivery SET op_json='{}'")
            else:
                other.execute('DELETE FROM containment_delivery')
            conn.execute('BEGIN IMMEDIATE')
            try:
                assert answer(conn) == (operation == 'insert')
            finally:
                conn.rollback()
    finally:
        other.close()


@pytest.mark.parametrize('cold', [True, False])
def test_install_rechecks_schema_after_another_connection_wins(conn, monkeypatch, cold):
    from hermes_cli import kanban_db_connect as kbc
    if not cold:
        assert snapshots._install(conn)
        conn.execute('DROP TRIGGER kanban_delivery_revision_insert')
    other = kbc.connect(Path(conn.execute('PRAGMA database_list').fetchone()[2]))
    original = snapshots._trusted
    raced = []

    def interleave(db):
        result = original(db)
        if db is conn and not raced:
            raced.append(True)
            assert snapshots._install(other)
        return result

    monkeypatch.setattr(snapshots, '_trusted', interleave)
    try:
        assert snapshots._install(conn)
        assert original(conn)
        with snapshots.page_snapshot(conn, enabled=True):
            conn.execute('BEGIN IMMEDIATE')
            try:
                assert snapshots.operations(conn) == ()
            finally:
                conn.rollback()
    finally:
        other.close()


@pytest.mark.parametrize('mutation', [
    'DELETE FROM kanban_delivery_revision',
    'UPDATE kanban_delivery_revision SET revision=-1',
    'UPDATE kanban_delivery_revision SET revision=0.5',
    "UPDATE kanban_delivery_revision SET revision='bad'",
    'UPDATE kanban_delivery_revision SET revision=9223372036854775807',
])
def test_corrupt_counter_is_never_certified_or_reset(conn, mutation):
    assert snapshots._install(conn)
    conn.execute(mutation)
    before = [tuple(r) for r in conn.execute('SELECT * FROM kanban_delivery_revision')]
    with snapshots.page_snapshot(conn, enabled=True):
        assert snapshots._SNAPSHOT.get() is None
    assert [tuple(r) for r in conn.execute('SELECT * FROM kanban_delivery_revision')] == before


@pytest.mark.parametrize('mutation', [
    'DROP TABLE containment_delivery',
    'DELETE FROM kanban_sync_state',
    'CREATE TEMP TABLE containment_delivery(request_uid,board,gateway,op_json,confirmed)',
    "ATTACH DATABASE ':memory:' AS unrelated",
    'CREATE TABLE kanban_delivery_revision(unrecognized)',
])
def test_unsupported_preflight_is_inert(conn, mutation):
    conn.execute(mutation)
    with snapshots.page_snapshot(conn, enabled=True):
        assert snapshots._SNAPSHOT.get() is None
    assert not conn.in_transaction


def test_context_cleans_up_after_failure_and_does_not_cross_connections(conn):
    from hermes_cli import kanban_db_connect as kbc
    put(conn, op())
    other = kbc.connect(Path(conn.execute('PRAGMA database_list').fetchone()[2]))
    try:
        with pytest.raises(RuntimeError, match='abort'):
            with snapshots.page_snapshot(conn, enabled=True):
                other.execute('BEGIN IMMEDIATE')
                try:
                    assert snapshots.operations(other) is None
                finally:
                    other.rollback()
                raise RuntimeError('abort')
        assert snapshots._SNAPSHOT.get() is None
        assert not conn.in_transaction
    finally:
        other.close()


def test_decode_only_before_writer_and_identity_switch_back(conn, monkeypatch):
    put(conn, op())
    original = json.loads
    reads = []

    def decode(raw):
        reads.append(conn.in_transaction)
        return original(raw)

    monkeypatch.setattr(json, 'loads', decode)
    with snapshots.page_snapshot(conn, enabled=True):
        # Decoding is in a read-only snapshot, never the writer reservation.
        assert reads
        reads.clear()
        conn.execute('BEGIN IMMEDIATE')
        try:
            assert answer(conn)
            assert not reads
            conn.execute("UPDATE kanban_sync_state SET gateway_id='foreign'")
            assert snapshots.operations(conn) is None
            assert not answer(conn)
            conn.execute("UPDATE kanban_sync_state SET gateway_id='worker'")
            assert snapshots.operations(conn) is not None
            assert answer(conn)
        finally:
            conn.rollback()


def test_nested_and_disabled_scopes_never_certify(conn):
    put(conn, op())
    with snapshots.page_snapshot(conn, enabled=False):
        assert snapshots._SNAPSHOT.get() is None
    conn.execute('BEGIN IMMEDIATE')
    try:
        with snapshots.page_snapshot(conn, enabled=True):
            assert snapshots.operations(conn) is None
    finally:
        conn.rollback()
