"""Online handoff fences old SQLite handles, not just fresh selectors."""
from __future__ import annotations

from tests.fixtures import cron_sqlite as cron_sqlite_oracle

import json
import sqlite3
from persistence.core.errors import StoreUnavailable

import pytest

from cron import delivery_queue, executions, incidents, notepad
from cron.storage import config, migrate_cron


@pytest.fixture
def sources(tmp_path, monkeypatch):
    home = tmp_path / "home"
    (home / "cron").mkdir(parents=True)
    monkeypatch.setenv("HERMES_AURORA_PRIMARY", "0")
    monkeypatch.setenv("HERMES_AURORA_CRON", "1")
    monkeypatch.setenv("HERMES_AURORA_CP_URL", "http://127.0.0.1:1")
    initializers = {"executions.db": (cron_sqlite_oracle.executions_schema, cron_sqlite_oracle.incidents_schema),
                    "notepad.db": (cron_sqlite_oracle.notepad_schema,),
                    "deliveries.db": (cron_sqlite_oracle.delivery_queue_schema,)}
    remote = tmp_path / "remote.db"
    for filename, group in initializers.items():
        for path in (home / "cron" / filename, remote):
            with sqlite3.connect(path) as conn:
                for initialize in group:
                    initialize(conn)
    return home, remote


def insert_execution(conn, status="running"):
    conn.execute("INSERT INTO executions (id,job_id,source,process_id,pid,status,claimed_at) "
                 "VALUES ('one','job','cron','owner',1,?,'2026-12-04')", (status,))
    conn.commit()


def test_admission_drain_then_retained_handle_fence(sources):
    from cron.storage.handoff import prepare
    home, _ = sources
    old = sqlite3.connect(home / "cron" / "executions.db")
    try:
        insert_execution(old)
        assert prepare(home)["phase"] == "draining"
        with pytest.raises(sqlite3.IntegrityError, match="cron handoff"):
            old.execute("INSERT INTO executions SELECT 'two',job_id,source,process_id,pid,"
                        "process_started_at,status,handoff_pending,handoff_started_at,claimed_at,"
                        "started_at,finished_at,error,delivery_outcome,scheduled_instant,progress_at FROM executions")
        old.rollback()
        old.execute("UPDATE executions SET status='completed' WHERE id='one'")
        old.commit()
        assert prepare(home)["phase"] == "frozen"
        with pytest.raises(sqlite3.IntegrityError, match="cron handoff"):
            old.execute("UPDATE executions SET error='late' WHERE id='one'")
        old.rollback()
        assert old.execute("SELECT status FROM executions").fetchone()[0] == "completed"
    finally:
        old.close()


@pytest.mark.parametrize("operation", ["INSERT", "UPDATE", "DELETE"])
def test_freezes_every_existing_table_and_preserves_absence(sources, operation):
    from cron.storage.handoff import prepare
    home, _ = sources
    (home / "cron" / "notepad.db").unlink()
    prepare(home)
    assert not (home / "cron" / "notepad.db").exists()
    for filename, tables in migrate_cron.STORES.items():
        path = home / "cron" / filename
        if not path.exists():
            continue
        with sqlite3.connect(path) as conn:
            for table in tables:
                row = conn.execute("SELECT sql FROM sqlite_master WHERE type='trigger' AND name=?",
                                   (f"hermes_cron_frozen_{table}_{operation.lower()}",)).fetchone()
                assert row and "RAISE(ABORT" in row[0]


def test_catchup_required_before_live_receipt(sources, monkeypatch):
    from cron.storage.handoff import activate, prepare
    home, remote = sources
    with sqlite3.connect(home / "cron" / "executions.db") as conn:
        insert_execution(conn, "completed")
    prepare(home)
    real_migrate = migrate_cron.migrate
    calls = []

    def instrument(*args, **kwargs):
        calls.append(kwargs.get("catch_up", False))
        if kwargs.get("catch_up"):
            with pytest.raises(StoreUnavailable, match="catch-up"):
                config.live_primary_config(home)
        return real_migrate(*args, **kwargs)

    monkeypatch.setattr(migrate_cron, "migrate", instrument)
    result = activate(home, connection_factory=lambda _: sqlite3.connect(remote))
    assert calls == [False, True]
    assert result["initial"]["parity"] == "keys/counts/all-values"
    assert result["catch_up"]["fresh_transaction_verified"]
    assert config.live_primary_config(home) is not None
    receipt = json.loads((home / "cron-aurora-primary.json").read_text())
    assert receipt["phase"] == "ready"
    assert receipt["catch_up"]["tables"] == result["catch_up"]["tables"]


def test_cp_failure_keeps_fence_and_receipt_closed(sources, monkeypatch):
    from cron.storage.handoff import activate, prepare
    home, remote = sources
    prepare(home)
    real = migrate_cron.migrate

    def fail_catchup(*args, **kwargs):
        if kwargs.get("catch_up"):
            raise sqlite3.OperationalError("CP unavailable")
        return real(*args, **kwargs)

    monkeypatch.setattr(migrate_cron, "migrate", fail_catchup)
    with pytest.raises(sqlite3.OperationalError, match="CP unavailable"):
        activate(home, connection_factory=lambda _: sqlite3.connect(remote))
    with pytest.raises(StoreUnavailable, match="catch-up"):
        config.live_primary_config(home)
    monkeypatch.setattr(migrate_cron, "migrate", real)
    assert activate(home, connection_factory=lambda _: sqlite3.connect(remote))["phase"] == "ready"


def test_activation_requires_enforced_fence(sources):
    from cron.storage.handoff import activate
    home, remote = sources
    with pytest.raises(RuntimeError, match="fence"):
        activate(home, connection_factory=lambda _: sqlite3.connect(remote))
    assert not (home / "cron-aurora-primary.json").exists()


def test_delivery_must_finish_naturally(sources):
    from cron.storage.handoff import prepare
    home, _ = sources
    with sqlite3.connect(home / "cron" / "deliveries.db") as conn:
        conn.execute("INSERT INTO deliveries (execution_id,job_json,content,status,created_at) "
                     "VALUES ('one','{}','payload','pending','now')")
        conn.commit()
        assert prepare(home)["phase"] == "draining"
        conn.execute("UPDATE deliveries SET status='delivering'")
        conn.commit()
        assert prepare(home)["phase"] == "draining"
        conn.execute("UPDATE deliveries SET status='delivered'")
        conn.commit()
        assert prepare(home)["phase"] == "frozen"


def test_conflicting_admission_trigger_refuses(sources):
    from cron.storage.handoff import prepare
    home, _ = sources
    with sqlite3.connect(home / "cron" / "executions.db") as conn:
        conn.execute("CREATE TRIGGER hermes_cron_no_admission BEFORE INSERT ON executions "
                     "BEGIN SELECT 1; END")
    with pytest.raises(RuntimeError, match="admission fence"):
        prepare(home)


def test_optional_constructor_cannot_recreate_absent_source(sources, monkeypatch):
    from cron.storage import connect_primary
    from cron.storage.handoff import prepare
    home, _ = sources
    (home / "cron" / "notepad.db").unlink()
    prepare(home)
    monkeypatch.setenv("HERMES_AURORA_CRON", "0")
    with pytest.raises(StoreUnavailable, match="Aurora activation"):
        connect_primary(home / "cron" / "notepad.db", home=home)
    assert not (home / "cron" / "notepad.db").exists()


def test_cached_statement_and_read_snapshot_cannot_write(sources):
    from cron.storage.handoff import prepare
    home, _ = sources
    path = home / "cron" / "executions.db"
    old = sqlite3.connect(path)
    reader = sqlite3.connect(path)
    try:
        old.execute("PRAGMA journal_mode=WAL")
        insert_execution(old, "completed")
        old.execute("UPDATE executions SET error=? WHERE id='one'", ("before",))
        old.commit()
        reader.execute("BEGIN")
        assert reader.execute("SELECT error FROM executions").fetchone()[0] == "before"
        prepare(home)
        with pytest.raises(sqlite3.IntegrityError, match="cron handoff"):
            old.execute("UPDATE executions SET error=? WHERE id='one'", ("after",))
        old.rollback()
        with pytest.raises(sqlite3.OperationalError, match="locked"):
            reader.execute("UPDATE executions SET error='snapshot' WHERE id='one'")
        reader.rollback()
        with pytest.raises(sqlite3.IntegrityError, match="cron handoff"):
            reader.execute("DELETE FROM executions")
    finally:
        old.close()
        reader.close()


@pytest.mark.parametrize("table,filename,insert", [
    ("executions", "executions.db", "INSERT INTO executions (id,job_id,source,process_id,pid,status,claimed_at) VALUES ('x','j','s','p',1,'completed','now')"),
    ("cron_incidents", "executions.db", "INSERT INTO cron_incidents (id,job_id,error_sig,state,first_seen_at,last_seen_at,error) VALUES ('x','j','e','closed','now','now','e')"),
    ("cron_notepad", "notepad.db", "INSERT INTO cron_notepad VALUES ('j','k','v','now')"),
    ("deliveries", "deliveries.db", "INSERT INTO deliveries (execution_id,job_json,content,status,created_at) VALUES ('x','{}','','delivered','now')"),
    ("delivery_tombstones", "deliveries.db", "INSERT INTO delivery_tombstones VALUES ('x','delivered','now')"),
])
def test_every_table_rejects_real_mutations(sources, table, filename, insert):
    from cron.storage.handoff import prepare
    home, _ = sources
    with sqlite3.connect(home / "cron" / filename) as old:
        old.execute(insert)
        old.commit()
        prepare(home)
        column = old.execute(f"PRAGMA table_info({table})").fetchone()[1]
        for sql in (insert, f"UPDATE {table} SET {column}={column}", f"DELETE FROM {table}"):
            with pytest.raises(sqlite3.IntegrityError, match="cron handoff"):
                old.execute(sql)
            old.rollback()
        assert old.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0] == 1

