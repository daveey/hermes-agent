"""The operator importer tolerates absent optional stores without creating them."""
from __future__ import annotations

from tests.fixtures import cron_sqlite as cron_sqlite_oracle

import json
import sqlite3
from persistence.core.errors import StoreUnavailable

import pytest

from cron.storage import migrate_cron as migration


@pytest.fixture
def stores(tmp_path, monkeypatch):
    home = tmp_path / "home"
    (home / "cron").mkdir(parents=True)
    monkeypatch.setenv("HERMES_AURORA_PRIMARY", "1")
    monkeypatch.setenv("HERMES_AURORA_CP_URL", "http://127.0.0.1:1")
    remote = tmp_path / "destination.db"
    for path, tables in [(home / "cron" / "executions.db", migration.STORES["executions.db"]),
                         (remote, {k: v for group in migration.STORES.values() for k, v in group.items()})]:
        with sqlite3.connect(path) as conn:
            for table, keys in tables.items():
                columns = ",".join(f"{key} TEXT NOT NULL" for key in keys)
                conn.execute(f"CREATE TABLE {table} ({columns}, value TEXT, PRIMARY KEY ({','.join(keys)}))")
            if path != remote:
                conn.execute("INSERT INTO executions VALUES ('one','source')")
    return home, remote


@pytest.mark.parametrize("apply", [False, True])
def test_absent_optional_stores_are_zero_rows(stores, apply):
    home, remote = stores
    result = migration.migrate(home, apply=apply, source_quiesced=apply,
                               connection_factory=lambda _: sqlite3.connect(remote))
    assert result["absent"] == ["notepad.db", "deliveries.db"]
    assert set(result["tables"]) == {t for tables in migration.STORES.values() for t in tables}
    assert result["tables"]["executions"]["count"] == 1
    assert all(result["tables"][t]["count"] == 0 for t in (
        "cron_incidents", "cron_notepad", "deliveries", "delivery_tombstones"))
    assert not (home / "cron" / "notepad.db").exists()
    assert not (home / "cron" / "deliveries.db").exists()
    with sqlite3.connect(remote) as conn:
        assert conn.execute("SELECT COUNT(*) FROM executions").fetchone()[0] == int(apply)


@pytest.mark.parametrize("apply", [False, True])
def test_catch_up_retains_newer_destination_and_imports_missing_keys(stores, apply):
    import json
    home, remote = stores
    config = migration.primary_config(home)
    (home / "cron-aurora-primary.json").write_text(json.dumps({"version": 1, "scope": config.scope}))
    with sqlite3.connect(home / "cron" / "executions.db") as conn:
        conn.execute("INSERT INTO executions VALUES ('late','late-source')")
    with sqlite3.connect(remote) as conn:
        conn.execute("INSERT INTO executions VALUES ('one','newer')")
        conn.execute("INSERT INTO executions VALUES ('remote-only','authoritative')")
    result = migration.migrate(home, apply=apply, source_quiesced=apply, catch_up=True,
                               connection_factory=lambda _: sqlite3.connect(remote))
    assert result["retained_conflicts"]["executions"] == 1
    with sqlite3.connect(remote) as conn:
        rows = dict(conn.execute("SELECT id,value FROM executions"))
    assert rows["one"] == "newer"
    assert rows["remote-only"] == "authoritative"
    assert ("late" in rows) == apply


@pytest.mark.parametrize("status", ["delivered", "unknown", "suppressed", "failed", None])
@pytest.mark.parametrize("tombstone_home", ["source", "destination"])
@pytest.mark.parametrize("apply", [False, True])
def test_catch_up_does_not_resurrect_pruned_deliveries(tmp_path, monkeypatch, status, tombstone_home, apply):
    from cron import delivery_queue, executions, incidents, notepad

    home = tmp_path / "home"
    (home / "cron").mkdir(parents=True)
    remote = tmp_path / "destination.db"
    monkeypatch.setenv("HERMES_AURORA_PRIMARY", "1")
    monkeypatch.setenv("HERMES_AURORA_CP_URL", "http://127.0.0.1:1")
    with sqlite3.connect(home / "cron" / "executions.db") as conn:
        cron_sqlite_oracle.executions_schema(conn)
        cron_sqlite_oracle.incidents_schema(conn)
    source = home / "cron" / "deliveries.db"
    for path in (source, remote):
        with sqlite3.connect(path) as conn:
            cron_sqlite_oracle.delivery_queue_schema(conn)
            if path == remote:
                cron_sqlite_oracle.executions_schema(conn)
                cron_sqlite_oracle.incidents_schema(conn)
                cron_sqlite_oracle.notepad_schema(conn)
    tombstone_path = source if tombstone_home == "source" else remote
    if status is not None:
        with sqlite3.connect(tombstone_path) as conn:
            conn.execute("INSERT INTO deliveries (execution_id,job_json,content,status,created_at,finished_at) "
                         "VALUES ('old','{}','',?,'2026-01-01T00:00:00Z','2026-01-02T00:00:00Z')", (status,))
            monkeypatch.setattr(delivery_queue, "MAX_TERMINAL_DELIVERIES", 0)
            for sql, params in delivery_queue._terminal_prune_statements():
                conn.execute(sql, params)
            assert conn.execute("SELECT COUNT(*) FROM deliveries").fetchone()[0] == 0
            assert conn.execute("SELECT terminal_status FROM delivery_tombstones").fetchone()[0] == status
    with sqlite3.connect(source) as conn:
        conn.execute("INSERT INTO deliveries (execution_id,job_json,content,status,created_at) "
                     "VALUES ('old','{}','stale pending','pending','2026-01-01T00:00:00Z')")
        conn.execute("INSERT INTO deliveries (execution_id,job_json,content,status,created_at) "
                     "VALUES ('healthy','{}','new pending','pending','2026-01-02T00:00:00Z')")
    config = migration.primary_config(home)
    (home / "cron-aurora-primary.json").write_text(json.dumps({"version": 1, "scope": config.scope}))
    result = migration.migrate(home, apply=apply, source_quiesced=apply, catch_up=True,
                               connection_factory=lambda _: sqlite3.connect(remote))
    assert result["fresh_transaction_verified"]
    assert result["tombstoned_deliveries"] == int(status is not None)
    with sqlite3.connect(remote) as conn:
        ids = {row[0] for row in conn.execute("SELECT execution_id FROM deliveries")}
        assert ids == ({"healthy"} | ({"old"} if status is None else set()) if apply else set())
        tombstones = list(conn.execute("SELECT execution_id,terminal_status FROM delivery_tombstones"))
        assert tombstones == ([("old", status)] if status is not None and (apply or tombstone_home == "destination") else [])
    def connect():
        conn = sqlite3.connect(remote)
        conn.row_factory = sqlite3.Row
        return cron_sqlite_oracle.OracleConnection(conn)
    monkeypatch.setattr(delivery_queue, "_connect", connect)
    claimed = delivery_queue.claim_next()
    assert (claimed["execution_id"] if claimed else None) == (
        ("old" if status is None else "healthy") if apply else None)


@pytest.mark.parametrize("status", ["delivered", "unknown", "suppressed", "failed"])
@pytest.mark.parametrize("tombstone_home", ["source", "destination", "unpruned"])
@pytest.mark.parametrize("apply", [False, True])
@pytest.mark.parametrize("destination_terminal", [False, True])
def test_catch_up_reconciles_previously_imported_pending(
        tmp_path, monkeypatch, status, tombstone_home, apply, destination_terminal):
    from cron import delivery_queue, executions, incidents, notepad

    home = tmp_path / "home"
    (home / "cron").mkdir(parents=True)
    remote = tmp_path / "destination.db"
    source = home / "cron" / "deliveries.db"
    monkeypatch.setenv("HERMES_AURORA_PRIMARY", "1")
    monkeypatch.setenv("HERMES_AURORA_CP_URL", "http://127.0.0.1:1")
    with sqlite3.connect(home / "cron" / "executions.db") as conn:
        cron_sqlite_oracle.executions_schema(conn)
        cron_sqlite_oracle.incidents_schema(conn)
    for path in (source, remote):
        with sqlite3.connect(path) as conn:
            cron_sqlite_oracle.delivery_queue_schema(conn)
            if path == remote:
                cron_sqlite_oracle.executions_schema(conn)
                cron_sqlite_oracle.incidents_schema(conn)
                cron_sqlite_oracle.notepad_schema(conn)
    with sqlite3.connect(source) as conn:
        conn.execute("INSERT INTO deliveries (execution_id,job_json,content,status,created_at) "
                     "VALUES ('old','{}','previously imported','pending','2026-01-01T00:00:00Z')")
    factory = lambda _: sqlite3.connect(remote)
    migration.migrate(home, apply=True, source_quiesced=True, connection_factory=factory)
    with sqlite3.connect(remote) as conn:
        if destination_terminal:
            conn.execute("UPDATE deliveries SET status='delivered', finished_at='2026-01-03T00:00:00Z', "
                         "error='retained metadata'")
        conn.execute("INSERT INTO deliveries (execution_id,job_json,content,status,created_at) "
                     "VALUES ('remote-only','{}','authoritative','pending','2026-02-01T00:00:00Z')")
    # Model a still-running old source writer finishing after the strict initial import.
    with sqlite3.connect(source) as conn:
        conn.execute("UPDATE deliveries SET status=?, finished_at='2026-01-02T00:00:00Z'", (status,))
        monkeypatch.setattr(delivery_queue, "MAX_TERMINAL_DELIVERIES", int(tombstone_home == "unpruned"))
        for sql, params in delivery_queue._terminal_prune_statements():
            conn.execute(sql, params)
        assert conn.execute("SELECT COUNT(*) FROM deliveries").fetchone()[0] == int(tombstone_home == "unpruned")
        conn.execute("INSERT INTO deliveries (execution_id,job_json,content,status,created_at) "
                     "VALUES ('healthy','{}','new work','pending','2026-01-02T00:00:00Z')")
        tombstone = ("old", status, "2026-01-02T00:00:00Z")
        assert conn.execute("SELECT * FROM delivery_tombstones").fetchall() == (
            [] if tombstone_home == "unpruned" else [tombstone])
    if tombstone_home == "destination":
        with sqlite3.connect(remote) as conn:
            conn.execute("INSERT INTO delivery_tombstones VALUES (?,?,?)", tombstone)
        with sqlite3.connect(source) as conn:
            conn.execute("DELETE FROM delivery_tombstones")
    with sqlite3.connect(remote) as conn:
        original = {table: conn.execute(f"SELECT * FROM {table}").fetchall()
                    for tables in migration.STORES.values() for table in tables}
    config = migration.primary_config(home)
    (home / "cron-aurora-primary.json").write_text(json.dumps({"version": 1, "scope": config.scope}))
    result = migration.migrate(home, apply=apply, source_quiesced=apply, catch_up=True,
                               connection_factory=factory)
    with sqlite3.connect(remote) as conn:
        actual = {table: conn.execute(f"SELECT * FROM {table}").fetchall() for table in original}
        if not apply:
            assert actual == original
        else:
            assert conn.execute("SELECT execution_id FROM deliveries ORDER BY execution_id").fetchall() == [
                ("healthy",), *([("old",)] if destination_terminal else []), ("remote-only",)]
            assert conn.execute("SELECT * FROM delivery_tombstones").fetchall() == (
                [tombstone] if not destination_terminal or tombstone_home == "destination" else [])
            if destination_terminal:
                assert conn.execute("SELECT * FROM deliveries WHERE execution_id='old'").fetchall() == [
                    original["deliveries"][0]]
    assert result["fresh_transaction_verified"]
    assert result["reconciled_deliveries"] == int(not destination_terminal)
    def connect():
        conn = sqlite3.connect(remote)
        conn.row_factory = sqlite3.Row
        return cron_sqlite_oracle.OracleConnection(conn)
    monkeypatch.setattr(delivery_queue, "_connect", connect)
    claimed = delivery_queue.claim_next()
    assert claimed["execution_id"] == ("healthy" if apply else "remote-only" if destination_terminal else "old")


def test_destination_terminal_classification_preserves_all_outcomes():
    statuses = ("pending", "delivering", "delivered", "unknown", "suppressed", "failed")
    rows = {(status,): (status, status) for status in statuses}
    assert migration.terminal_delivery_keys(rows, ("execution_id", "status")) == {
        (status,) for status in statuses[2:]}


def test_reconciliation_batches_are_atomic_and_preserve_unrelated_rows(tmp_path):
    remote = tmp_path / "destination.db"
    with sqlite3.connect(remote) as conn:
        conn.execute("CREATE TABLE deliveries (execution_id TEXT PRIMARY KEY, value TEXT)")
        rows = {(str(i),): (str(i), "payload") for i in range(205)}
        conn.executemany("INSERT INTO deliveries VALUES (?,?)", rows.values())
    original = {"deliveries": rows, "delivery_tombstones": {}}
    source = {"delivery_tombstones": {key: (key[0], "delivered", None) for key in list(rows)[:201]}}
    for apply in (False, True):
        with sqlite3.connect(remote) as conn:
            retained = migration.reconcile_deliveries(conn, source, original, set())
            assert retained["deliveries"] == {key: rows[key] for key in list(rows)[201:]}
            assert dict(conn.execute("SELECT * FROM deliveries")) == dict(retained["deliveries"].values())
            if apply:
                conn.commit()
            else:
                conn.rollback()
        with sqlite3.connect(remote) as conn:
            assert dict(conn.execute("SELECT * FROM deliveries")) == dict(
                (retained if apply else original)["deliveries"].values())
    assert len(original["deliveries"]) == 205


def test_failure_after_reconciliation_rolls_back_delete_and_import(stores, monkeypatch):
    home, remote = stores
    source = home / "cron" / "deliveries.db"
    with sqlite3.connect(source) as conn:
        conn.execute("CREATE TABLE deliveries (execution_id TEXT NOT NULL, value TEXT, status TEXT, "
                     "PRIMARY KEY (execution_id))")
        conn.execute("CREATE TABLE delivery_tombstones (execution_id TEXT NOT NULL, value TEXT, "
                     "PRIMARY KEY (execution_id))")
        conn.execute("INSERT INTO delivery_tombstones VALUES ('old','terminal receipt')")
    with sqlite3.connect(remote) as conn:
        conn.execute("ALTER TABLE deliveries ADD COLUMN status TEXT")
        conn.execute("INSERT INTO deliveries VALUES ('old','pending payload','pending')")
        original = {table: conn.execute(f"SELECT * FROM {table}").fetchall()
                    for tables in migration.STORES.values() for table in tables}
    config = migration.primary_config(home)
    (home / "cron-aurora-primary.json").write_text(json.dumps({"version": 1, "scope": config.scope}))
    real_insert = migration.insert_rows
    def fail_after_insert(conn, spec, rows):
        assert conn.execute("SELECT COUNT(*) FROM deliveries").fetchone()[0] == 0
        real_insert(conn, spec, rows)
        assert conn.execute("SELECT COUNT(*) FROM delivery_tombstones").fetchone()[0] == 1
        raise RuntimeError("injected post-delete failure")
    monkeypatch.setattr(migration, "insert_rows", fail_after_insert)
    with pytest.raises(RuntimeError, match="injected post-delete"):
        migration.migrate(home, apply=True, source_quiesced=True, catch_up=True,
                          connection_factory=lambda _: sqlite3.connect(remote))
    with sqlite3.connect(remote) as conn:
        assert {table: conn.execute(f"SELECT * FROM {table}").fetchall() for table in original} == original


def test_catch_up_requires_activation(stores):
    home, remote = stores
    with pytest.raises(StoreUnavailable, match="activation receipt"):
        migration.migrate(home, catch_up=True, connection_factory=lambda _: sqlite3.connect(remote))


def test_missing_optional_table_is_recorded(stores):
    home, remote = stores
    with sqlite3.connect(home / "cron" / "executions.db") as conn:
        conn.execute("DROP TABLE cron_incidents")
    result = migration.migrate(home, connection_factory=lambda _: sqlite3.connect(remote))
    assert result["absent_tables"] == ["cron_incidents"]
    assert result["tables"]["cron_incidents"]["count"] == 0


def test_missing_executions_is_not_optional(stores):
    home, remote = stores
    (home / "cron" / "executions.db").unlink()
    with pytest.raises(sqlite3.OperationalError):
        migration.migrate(home, connection_factory=lambda _: sqlite3.connect(remote))


def test_absent_source_does_not_hide_destination_rows(stores):
    home, remote = stores
    with sqlite3.connect(remote) as conn:
        conn.execute("INSERT INTO cron_notepad VALUES ('job','key','unexpected')")
    with pytest.raises(RuntimeError, match="parity failed"):
        migration.migrate(home, apply=True, source_quiesced=True,
                          connection_factory=lambda _: sqlite3.connect(remote))
    with sqlite3.connect(remote) as conn:
        assert conn.execute("SELECT COUNT(*) FROM executions").fetchone()[0] == 0


@pytest.mark.parametrize("table", ["executions", "cron_notepad"])
def test_destination_schema_must_exist(stores, table):
    home, remote = stores
    with sqlite3.connect(remote) as conn:
        conn.execute(f"DROP TABLE {table}")
    with pytest.raises(RuntimeError, match="schema"):
        migration.migrate(home, connection_factory=lambda _: sqlite3.connect(remote))


def test_source_schema_mismatch_refuses(stores):
    home, remote = stores
    with sqlite3.connect(home / "cron" / "executions.db") as conn:
        conn.execute("ALTER TABLE executions ADD COLUMN extra TEXT")
    with pytest.raises(RuntimeError, match="schema mismatch"):
        migration.migrate(home, connection_factory=lambda _: sqlite3.connect(remote))


def test_apply_requires_quiet_source(stores):
    home, remote = stores
    with pytest.raises(RuntimeError, match="quiescence"):
        migration.migrate(home, apply=True, connection_factory=lambda _: sqlite3.connect(remote))


def test_cron_disabled_refuses_import(stores, monkeypatch):
    home, remote = stores
    monkeypatch.setenv("HERMES_AURORA_CRON", "0")
    with pytest.raises(RuntimeError, match="not selected"):
        migration.migrate(home, connection_factory=lambda _: sqlite3.connect(remote))


@pytest.mark.parametrize("rows", [[(None,)], [("same",), ("same",)]])
def test_invalid_keys_refuse(rows):
    with pytest.raises(RuntimeError, match="NULL or duplicate"):
        migration.row_map(rows, ("id",), ("id",))


def test_missing_required_table_refuses(stores):
    home, remote = stores
    with sqlite3.connect(home / "cron" / "executions.db") as conn:
        conn.execute("DROP TABLE executions")
    with pytest.raises(RuntimeError, match="invalid or absent"):
        migration.migrate(home, connection_factory=lambda _: sqlite3.connect(remote))


def test_final_source_change_refuses_activation(stores, monkeypatch):
    home, remote = stores
    real = migration.stamps
    calls = []
    def changed(path):
        calls.append(True)
        result = real(path)
        if len(calls) == 3:
            result["executions.db"][1] += 1
        return result
    monkeypatch.setattr(migration, "stamps", changed)
    with pytest.raises(RuntimeError, match="DO NOT activate"):
        migration.migrate(home, apply=True, source_quiesced=True,
                          connection_factory=lambda _: sqlite3.connect(remote))


def test_fresh_transaction_verification_is_required(stores, monkeypatch):
    home, remote = stores
    real = migration.destination
    calls = []
    def wrong(conn, spec):
        calls.append(True)
        result = real(conn, spec)
        if len(calls) == 3:
            result["executions"] = {}
        return result
    monkeypatch.setattr(migration, "destination", wrong)
    with pytest.raises(RuntimeError, match="fresh transaction"):
        migration.migrate(home, apply=True, source_quiesced=True,
                          connection_factory=lambda _: sqlite3.connect(remote))


def test_late_optional_creation_invalidates_fence(stores, monkeypatch):
    home, remote = stores
    real = migration.destination
    def changed(conn, spec):
        result = real(conn, spec)
        (home / "cron" / "notepad.db").touch()
        return result
    monkeypatch.setattr(migration, "destination", changed)
    with pytest.raises(RuntimeError, match="source changed"):
        migration.migrate(home, apply=True, source_quiesced=True,
                          connection_factory=lambda _: sqlite3.connect(remote))
