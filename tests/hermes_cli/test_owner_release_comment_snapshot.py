"""Bound aggregate checks and field transfer to one real WAL read snapshot."""
from pathlib import Path

import pytest

from hermes_cli import kanban_db_connect as kbc
from hermes_cli import kanban_release_certificate as cert
from hermes_cli import kanban_release_comment_provenance as comments
from tests.hermes_cli import test_owner_release_comment_provenance as helpers

fleet = helpers.fleet


def test_concurrent_commit_cannot_increase_source_transfer_after_aggregate_check(fleet):
    a = helpers.historical_operator(fleet)
    conn = a.f.h
    path = conn.execute('PRAGMA database_list').fetchone()[2]
    other = kbc.connect(Path(path))
    fired = []

    class Cursor:
        def __init__(self, cursor):
            self.cursor = cursor

        def fetchone(self):
            value = self.cursor.fetchone()
            if not fired:
                fired.append(True)
                # Actual second-connection COMMIT after aggregate reads, before
                # first-connection field transfer. No sleep or fake SQL answer.
                with kbc.write_txn(other):
                    other.execute("UPDATE task_comments SET body=? WHERE uid='comment-1'",
                                  ('x' * (comments.MAX_BYTES + 1),))
            return value

    class Reader:
        @property
        def in_transaction(self):
            return conn.in_transaction

        def execute(self, sql, args=()):
            cursor = conn.execute(sql, args)
            return Cursor(cursor) if sql.startswith('SELECT count(*)') else cursor

        def rollback(self):
            conn.rollback()

    try:
        raw = comments._inventory(Reader(), a.f.target, with_events=False)
        assert fired == [True]
        assert cert.parse(raw)['comments'][0]['body'] == 'Exact historical instruction'
        assert not conn.in_transaction
        assert other.execute("SELECT length(body) FROM task_comments WHERE uid='comment-1'").fetchone()[0] > comments.MAX_BYTES
        with pytest.raises(ValueError, match='source bounds'):
            comments._inventory(conn, a.f.target, with_events=False)
        assert not conn.in_transaction
    finally:
        other.close()


def test_inventory_leaves_existing_writer_and_its_pending_edits_owned_by_caller(fleet):
    a = helpers.historical_operator(fleet)
    with kbc.write_txn(a.f.h):
        a.f.h.execute("UPDATE task_comments SET body='caller-owned' WHERE uid='comment-1'")
        raw = comments._inventory(a.f.h, a.f.target)
        assert cert.parse(raw)['comments'][0]['body'] == 'caller-owned'
        assert a.f.h.in_transaction
    assert a.f.h.execute("SELECT body FROM task_comments WHERE uid='comment-1'").fetchone()[0] == 'caller-owned'


def test_inventory_exception_rolls_back_only_its_own_read_reservation(fleet, monkeypatch):
    a = helpers.historical_operator(fleet)

    def fails(conn, tid, *, with_events):
        assert conn.in_transaction
        raise ValueError('injected snapshot failure')

    monkeypatch.setattr(comments, '_snapshot', fails)
    with pytest.raises(ValueError, match='injected snapshot failure'):
        comments._inventory(a.f.h, a.f.target)
    assert not a.f.h.in_transaction
    with kbc.write_txn(a.f.h):
        with pytest.raises(ValueError, match='injected snapshot failure'):
            comments._inventory(a.f.h, a.f.target)
        assert a.f.h.in_transaction
