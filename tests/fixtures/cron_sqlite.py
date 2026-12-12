"""Test-only retained cron SQLite oracle; never imported by production cron.

Use install_cron_sqlite(monkeypatch) explicitly in unit tests. Aurora adapter tests
must keep the real constructors so production fail-closed selection is exercised.
"""
from __future__ import annotations

import sqlite3
import pytest
from contextlib import contextmanager
from pathlib import Path

from tests._fixtures.sqlite_util import add_column_if_missing, open_db
from typing import Optional

_STATUS_CHECK = "('claimed','running','completed','failed','unknown','cancelled','missed')"

def executions_schema(conn: sqlite3.Connection) -> None:
    conn.execute(
        f"""CREATE TABLE IF NOT EXISTS executions (
             id TEXT PRIMARY KEY,
             job_id TEXT NOT NULL,
             source TEXT NOT NULL,
             process_id TEXT NOT NULL,
             pid INTEGER NOT NULL,
             process_started_at INTEGER,
             status TEXT NOT NULL CHECK(status IN
               {_STATUS_CHECK}),
             handoff_pending INTEGER NOT NULL DEFAULT 0,
             handoff_started_at REAL,
             claimed_at TEXT NOT NULL,
             started_at TEXT,
             finished_at TEXT,
             error TEXT
           )"""
    )
    widen_execution_status(conn)
    add_column_if_missing(
        conn, "executions", "handoff_pending",
        "handoff_pending INTEGER NOT NULL DEFAULT 0",
    )
    add_column_if_missing(
        conn, "executions", "handoff_started_at", "handoff_started_at REAL"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_executions_job_claimed "
        "ON executions(job_id, claimed_at DESC, id DESC)"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_executions_status_claimed "
        "ON executions(status, claimed_at DESC, id DESC)"
    )
    add_column_if_missing(conn, "executions", "delivery_outcome", "delivery_outcome TEXT")
    add_column_if_missing(conn, "executions", "scheduled_instant", "scheduled_instant TEXT")
    add_column_if_missing(conn, "executions", "progress_at", "progress_at TEXT")
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_executions_occurrence "
        "ON executions(job_id, scheduled_instant) WHERE status='completed'"
    )

def widen_execution_status(conn: sqlite3.Connection) -> None:
    """Rebuild a ledger created before ``cancelled``/``missed`` existed: SQLite cannot alter a
    CHECK constraint in place. Copies every column the old table has; runs once per file, and
    re-reads the schema under the write lock so two processes opening it together rebuild once."""
    def current_sql() -> Optional[str]:
        row = conn.execute(
            "SELECT sql FROM sqlite_master WHERE type='table' AND name='executions'").fetchone()
        return row[0] if row is not None else None

    if "'missed'" in (current_sql() or "'missed'"):
        return
    conn.commit()
    conn.execute("BEGIN IMMEDIATE")
    try:
        old_sql = current_sql() or "'missed'"
        if "'missed'" not in old_sql:
            columns = ", ".join(r[1] for r in conn.execute("PRAGMA table_info(executions)"))
            conn.execute("ALTER TABLE executions RENAME TO executions_pre_widen")
            conn.execute(old_sql.replace("'unknown')", "'unknown','cancelled','missed')", 1))
            conn.execute(
                f"INSERT INTO executions ({columns}) SELECT {columns} FROM executions_pre_widen")
            conn.execute("DROP TABLE executions_pre_widen")
        conn.commit()
    except BaseException:
        conn.rollback()
        raise

def notepad_schema(conn: sqlite3.Connection) -> None:
    conn.execute(
        """CREATE TABLE IF NOT EXISTS cron_notepad (
             job_id TEXT NOT NULL,
             key TEXT NOT NULL,
             value TEXT NOT NULL,
             updated_at TEXT NOT NULL,
             PRIMARY KEY (job_id, key)
           )"""
    )

def incidents_schema(conn: sqlite3.Connection) -> None:
    conn.execute(
        """CREATE TABLE IF NOT EXISTS cron_incidents (
             id            TEXT PRIMARY KEY,
             job_id        TEXT NOT NULL,
             error_sig     TEXT NOT NULL,
             state         TEXT NOT NULL,
             failure_type  TEXT NOT NULL DEFAULT 'unknown',
             first_seen_at TEXT NOT NULL,
             last_seen_at  TEXT NOT NULL,
             acked_at      TEXT,
             alerted_at    TEXT,
             closed_at     TEXT,
             error         TEXT NOT NULL,
             output_file   TEXT
           )"""
    )
    # Ledgers created before the alert-once gate lack ``alerted_at``; add it in place.
    add_column_if_missing(conn, "cron_incidents", "alerted_at", "alerted_at TEXT")
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_cron_incidents_job "
        "ON cron_incidents(job_id)"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_cron_incidents_state "
        "ON cron_incidents(state)"
    )

def delivery_queue_schema(conn: sqlite3.Connection) -> None:
    # SQLite cannot widen a CHECK in place. Preserve all old rows atomically,
    # including claimed sends, while admitting a distinct never-sent disposition.
    for table in ("deliveries", "delivery_tombstones"):
        row = conn.execute("SELECT sql FROM sqlite_master WHERE type='table' AND name=?", (table,)).fetchone()
        if row and "'suppressed'" not in row[0]:
            conn.execute("SAVEPOINT notification_disposition")
            try:
                conn.execute(f"ALTER TABLE {table} RENAME TO {table}_old")
                conn.execute(row[0].replace("'unknown'", "'unknown','suppressed'"))
                conn.execute(f"INSERT INTO {table} SELECT * FROM {table}_old")
                conn.execute(f"DROP TABLE {table}_old")
                conn.execute("RELEASE notification_disposition")
            except BaseException:
                conn.execute("ROLLBACK TO notification_disposition")
                conn.execute("RELEASE notification_disposition")
                raise

    conn.execute(
        """CREATE TABLE IF NOT EXISTS deliveries (
             execution_id TEXT PRIMARY KEY,
             job_json TEXT NOT NULL,
             content TEXT NOT NULL,
             for_failure INTEGER NOT NULL DEFAULT 0,
             status TEXT NOT NULL CHECK(status IN
               ('pending','delivering','delivered','failed','unknown','suppressed')),
             owner_process_id TEXT,
             owner_pid INTEGER,
             owner_started_at INTEGER,
             created_at TEXT NOT NULL,
             finished_at TEXT,
             error TEXT
           )"""
    )
    conn.execute(
        """CREATE TABLE IF NOT EXISTS delivery_tombstones (
             execution_id TEXT PRIMARY KEY,
             terminal_status TEXT NOT NULL CHECK(terminal_status IN
               ('delivered','failed','unknown','suppressed')),
             finished_at TEXT
           )"""
    )
    add_column_if_missing(
        conn, "deliveries", "for_failure",
        "for_failure INTEGER NOT NULL DEFAULT 0",
    )

class OracleConnection:
    """SQLite SQL oracle with the remote connection's batch/observation interface."""
    def __init__(self, conn):
        self.conn = conn

    def __getattr__(self, name):
        return getattr(self.conn, name)

    def __enter__(self):
        self.conn.__enter__()
        return self

    def __exit__(self, *args):
        return self.conn.__exit__(*args)

    def exec_batch(self, statements, *, read_only=False):
        return [self.conn.execute(sql, params) for sql, params in statements]

    def exec_one(self, sql, parameters=(), *, read_only=False, timeout=30):
        return self.conn.execute(sql, parameters)

    def pending_delivery_keys(self):
        return tuple(row[0] for row in self.conn.execute(
            "SELECT execution_id FROM deliveries WHERE status='pending' ORDER BY execution_id"))


def install_cron_sqlite(monkeypatch=None):
    """Explicitly replace cron constructors in a unit test, not via a runtime selector."""
    monkeypatch = monkeypatch if monkeypatch is not None else pytest.MonkeyPatch()
    from cron import executions, incidents, notepad, delivery_queue, storage

    def open_oracle(path, initialize):
        path.parent.mkdir(parents=True, exist_ok=True)
        with constructor(path):
            return OracleConnection(open_db(
                path, db_label="test-only cron oracle", synchronous_full=True,
                busy_timeout_ms=30000, initialize=initialize))

    def inspect_executions(path, *, home=None):
        del home
        if Path(path).name != 'executions.db':
            raise AssertionError('explicit cron inspection oracle only supports executions.db')
        return open_oracle(Path(path), executions_schema)

    monkeypatch.setattr(storage, 'connect_primary', inspect_executions)
    monkeypatch.setattr(executions, "_connect", lambda: open_oracle(
        executions.EXECUTIONS_FILE or executions.get_hermes_home().resolve() / "cron" / "executions.db", executions_schema))
    monkeypatch.setattr(incidents, "_connect", lambda: open_oracle(incidents._db_path(), incidents_schema))
    monkeypatch.setattr(notepad, "_connect", lambda: open_oracle(notepad._current_notepad_file(), notepad_schema))
    monkeypatch.setattr(delivery_queue, "_connect", lambda: open_oracle(delivery_queue._path(), delivery_queue_schema))


@pytest.fixture
def cron_sqlite(monkeypatch):
    """Opt-in retained local oracle for scheduler unit tests only."""
    install_cron_sqlite(monkeypatch)


@pytest.fixture(autouse=True)
def local_cron_oracle(monkeypatch):
    """Import explicitly in historical cron consumer modules, never globally."""
    install_cron_sqlite(monkeypatch)


@contextmanager
def constructor(path: Path):
    """Fixture overrides stay local; real owning-home constructors lease creation."""
    from hermes_constants import get_hermes_home
    from cron.storage.fence import activity

    home = get_hermes_home().resolve()
    if path.resolve() not in {(home / "cron" / name).resolve() for name in (
        "executions.db", "notepad.db", "deliveries.db"
    )}:
        yield
        return
    with activity(home):
        if (home / "cron-source-fenced.json").exists():
            raise sqlite3.OperationalError("cron source fenced; scoped Aurora activation required")
        yield
