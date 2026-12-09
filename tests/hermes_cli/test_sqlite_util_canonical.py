"""Invariants for the canonical SQLite connect/transaction layer (``hermes_cli/sqlite_util.py``).

Every small store used to carry its own connect + PRAGMA + ``with conn:`` stack, so the #69567 fd-leak
fix and the WAL fallback rules had to be re-pasted per module (and at least one copy missed each).
These tests pin the contract: one opener, one closer, and every store routed through them.
"""

from __future__ import annotations

import sqlite3

import pytest

from tests._fixtures import sqlite_util


def test_transaction_closes_the_connection_even_when_the_body_raises(tmp_path):
    db = tmp_path / "t.db"
    conn = sqlite_util.open_db(db, db_label="t.db", wal=False)
    conn.execute("CREATE TABLE t (x)")
    conn.commit()

    with pytest.raises(RuntimeError):
        with sqlite_util.transaction(conn) as c:
            c.execute("INSERT INTO t VALUES (1)")
            raise RuntimeError("mid-transaction")

    # Rolled back AND closed: a closed connection refuses every statement.
    with pytest.raises(sqlite3.ProgrammingError):
        conn.execute("SELECT 1")
    with sqlite3.connect(db) as check:
        assert check.execute("SELECT count(*) FROM t").fetchone()[0] == 0

    # The success path closes too.
    conn = sqlite_util.open_db(db, db_label="t.db", wal=False)
    with sqlite_util.transaction(conn) as c:
        c.execute("INSERT INTO t VALUES (2)")
    with pytest.raises(sqlite3.ProgrammingError):
        conn.execute("SELECT 1")


def test_open_db_closes_the_half_open_connection_when_initialize_raises(monkeypatch, tmp_path):
    opened = []
    real_connect = sqlite3.connect

    def tracking_connect(*args, **kwargs):
        conn = real_connect(*args, **kwargs)
        opened.append(conn)
        return conn

    monkeypatch.setattr(sqlite_util.sqlite3, "connect", tracking_connect)

    def broken(conn):
        raise sqlite3.OperationalError("boom")

    with pytest.raises(sqlite3.OperationalError):
        sqlite_util.open_db(tmp_path / "x.db", db_label="x.db", wal=False, initialize=broken)
    assert len(opened) == 1
    with pytest.raises(sqlite3.ProgrammingError):
        opened[0].execute("SELECT 1")


def test_runtime_raw_sql_api_refuses_without_opening_an_engine(monkeypatch, tmp_path):
    from hermes_cli import sqlite_util as retired
    from persistence.core.errors import CapabilityUnsupported

    def veto(*args, **kwargs):
        pytest.fail("retired helper acquired an engine")
    monkeypatch.setattr(sqlite3, "connect", veto)
    with pytest.raises(CapabilityUnsupported):
        retired.open_db(tmp_path / "x.db", db_label="x.db")
    with pytest.raises(CapabilityUnsupported):
        retired.add_column_if_missing(None, "table", "column", "column TEXT")
    assert not (tmp_path / "x.db").exists()
