"""A selected Aurora metrics home never opens or recreates its retired SQLite file."""
import json
import sqlite3
from pathlib import Path

import pytest
from persistence.core.errors import StoreUnavailable, PermanentStoreError

from cron.storage.config import PrimaryConfig
from hermes_cli.observability import shared_metrics
from hermes_cli.observability.metrics_store import aurora


@pytest.fixture
def activated(tmp_path, monkeypatch):
    monkeypatch.setattr(aurora, "get_hermes_home", lambda: tmp_path)
    monkeypatch.setattr(shared_metrics, "get_hermes_home", lambda: tmp_path)
    config = PrimaryConfig("http://127.0.0.1:1", "private-token", "home-test")
    monkeypatch.setattr(aurora, "primary_config", lambda home: config)
    aurora.receipt_path(tmp_path).write_text(json.dumps({"version": 1, "scope": "metrics-home-test"}))
    return tmp_path


def test_live_selection_and_explicit_fixture_exclusion(activated):
    live = activated / "telemetry/shared_metrics/metrics.sqlite3"
    assert aurora.live_config(live).scope == "metrics-home-test"
    assert aurora.live_config(activated / "fixture.sqlite3") is None
    assert not live.exists()


@pytest.mark.parametrize("receipt", [{}, {"version": True, "scope": "metrics-home-test"}, {"version": 1, "scope": "wrong"}, []])
def test_bad_activation_never_falls_back(activated, receipt):
    aurora.receipt_path(activated).write_text(json.dumps(receipt))
    with pytest.raises(StoreUnavailable):
        shared_metrics.SharedMetricsStore()
    assert not (activated / "telemetry/shared_metrics/metrics.sqlite3").exists()


def test_activated_home_missing_config_fails_closed(activated, monkeypatch):
    monkeypatch.setattr(aurora, "primary_config", lambda home: None)
    with pytest.raises(StoreUnavailable):
        shared_metrics.SharedMetricsStore()


def test_selected_store_schema_and_commit_without_sqlite(activated, monkeypatch):
    calls = []

    def post(self, path, payload, **kwargs):
        calls.append((path, payload))
        if path == "/tx/begin":
            return {"tx_id": "test-tx"}
        sql = payload.get("sql", "")
        if "PRAGMA table_info" in sql:
            return {"columns": ["name"], "rows": [[c] for c, _ in shared_metrics._SEND_COLUMNS], "rowcount": len(shared_metrics._SEND_COLUMNS)}
        if "SELECT value FROM telemetry_state WHERE key = 'schema_version'" in sql:
            return {"columns": ["value"], "rows": [["2"]], "rowcount": 1}
        return {"columns": [], "rows": [], "rowcount": 0}

    def forbidden(*args, **kwargs):
        pytest.fail("selected Aurora store attempted SQLite access")

    monkeypatch.setattr(aurora.Connection, "_post", post)
    monkeypatch.setattr(sqlite3, "connect", forbidden)
    store = shared_metrics.SharedMetricsStore()
    assert store._primary.scope == "metrics-home-test"
    assert any(payload.get("sql") == "BEGIN IMMEDIATE" for _, payload in calls)
    assert any(path.endswith("/commit") for path, _ in calls)
    assert not store.database_path.exists()


def test_unavailable_primary_leaves_existing_file_unchanged(activated, monkeypatch):
    path = activated / "telemetry/shared_metrics/metrics.sqlite3"
    path.parent.mkdir(parents=True)
    path.write_bytes(b"retired-db-sentinel")
    before = path.stat().st_mtime_ns, path.stat().st_size

    def unavailable(*args, **kwargs):
        raise StoreUnavailable("control plane unavailable")

    monkeypatch.setattr(aurora.Connection, "_post", unavailable)
    monkeypatch.setattr(sqlite3, "connect", lambda *a, **k: pytest.fail("SQLite fallback"))
    with pytest.raises(StoreUnavailable):
        shared_metrics.SharedMetricsStore()
    assert (path.stat().st_mtime_ns, path.stat().st_size) == before


def test_standalone_read_is_one_readonly_batch_without_retained_transaction():
    conn = aurora.Connection(PrimaryConfig("http://127.0.0.1:1", "token", "metrics-home-test"))
    calls = []

    def post(path, payload, **kwargs):
        calls.append((path, payload))
        return {"results": [{"columns": ["value"], "rows": [["yesterday"]], "rowcount": 1}]}

    conn._post = post
    row = conn.read("SELECT value FROM telemetry_state WHERE key = ?", ("snapshot",)).fetchone()
    assert row["value"] == "yesterday"
    assert not conn.in_transaction
    conn.close()
    assert calls == [("/exec", {"read_only": True, "statements": [{
        "sql": "SELECT value FROM telemetry_state WHERE key = ?", "params": ["snapshot"],
    }]})]


def test_standalone_read_refuses_to_escape_existing_write_transaction():
    conn = aurora.Connection(PrimaryConfig("http://127.0.0.1:1", "token", "metrics-home-test"))
    calls = []

    def post(path, payload, **kwargs):
        calls.append(path)
        return {"tx_id": "test-tx"} if path == "/tx/begin" else {"columns": [], "rows": [], "rowcount": 0}

    conn._post = post
    conn.execute("BEGIN IMMEDIATE")
    with pytest.raises(PermanentStoreError):
        conn.read("SELECT 1")
    conn.close()
    assert "/exec" not in calls


def _batch_store(tmp_path, monkeypatch, rows):
    from contextlib import contextmanager

    store = object.__new__(shared_metrics.SharedMetricsStore)
    store.outbox_directory = tmp_path
    conn = aurora.Connection(PrimaryConfig("http://127.0.0.1:1", "token", "metrics-home-test"))
    calls = []

    def post(path, payload, **kwargs):
        assert path == "/exec", "must not retain an HTTP transaction"
        calls.append(payload)
        return {"results": [
            {"columns": list(rows[0]) if rows else ["package_id"],
             "rows": [list(row.values()) for row in rows], "rowcount": len(rows)}
            if payload["read_only"] else {"columns": [], "rows": [], "rowcount": 0}
            for _ in payload["statements"]
        ]}

    conn._post = post

    @contextmanager
    def connection(**kwargs):
        with conn:
            yield conn

    monkeypatch.setattr(store, "_connection", connection)
    return store, conn, calls


def test_export_acknowledgement_is_one_stateless_write(tmp_path, monkeypatch):
    store, conn, calls = _batch_store(tmp_path, monkeypatch, [
        {"package_id": "package", "payload_json": '{"metric": 1}'},
    ])
    assert store._export_pending_packages() == [tmp_path / "package.json"]
    assert json.loads((tmp_path / "package.json").read_text()) == {"metric": 1}
    assert [call["read_only"] for call in calls] == [True, False]
    assert calls[1]["statements"][0] == {"sql": "BEGIN IMMEDIATE", "params": []}
    update = calls[1]["statements"][1]
    assert "exported_at IS NULL" in update["sql"]
    assert update["params"][1] == "package"
    assert not conn.in_transaction


def test_retention_cleanup_is_one_atomic_batch_and_keeps_unlink_failures(tmp_path, monkeypatch):
    store, conn, calls = _batch_store(tmp_path, monkeypatch, [
        {"package_id": "removed"}, {"package_id": "blocked"},
    ])
    (tmp_path / "removed.json").write_text("{}")
    # A directory cannot be unlinked; its database row must remain retryable.
    (tmp_path / "blocked.json").mkdir()
    store._prune_expired_history()
    assert not (tmp_path / "removed.json").exists()
    assert (tmp_path / "blocked.json").exists()
    assert [call["read_only"] for call in calls] == [True, False]
    statements = calls[1]["statements"]
    assert len(statements) == 4
    assert statements[0] == {"sql": "BEGIN IMMEDIATE", "params": []}
    assert "send_state IN ('sent', 'rejected')" in statements[1]["sql"]
    assert statements[2]["params"][0] == "removed"
    assert "exported_at < ?" in statements[2]["sql"]
    assert "value = packaged_value AND NOT EXISTS" in statements[3]["sql"]
    assert not conn.in_transaction


def test_counter_increment_and_deferred_drain_use_one_stateless_batch(tmp_path, monkeypatch):
    import threading
    from hermes_cli.observability.shared_metrics import CLIENT_ACTIVE_METRIC

    store, conn, calls = _batch_store(tmp_path, monkeypatch, [])
    store._deferred = []
    store._deferred_lock = threading.Lock()
    store._drain_at_exit = True
    resource = {"hermes_version": "0.1.0", "os_family": "linux", "architecture": "x86_64",
                "install_method": "git"}
    store.record_counter(CLIENT_ACTIVE_METRIC, {}, resource)
    assert len(calls) == 1
    statements = calls[0]["statements"]
    assert not calls[0]["read_only"]
    assert statements[0] == {"sql": "BEGIN IMMEDIATE", "params": []}
    assert "DO UPDATE SET value = counter_aggregates.value + excluded.value" in statements[1]["sql"]
    assert statements[1]["params"][-1] == 1
    assert not conn.in_transaction

    store._deferred = [store._counter_statement(CLIENT_ACTIVE_METRIC, {}, resource, "2026-12-12") for _ in range(2)]
    store.drain_deferred()
    assert len(calls) == 2
    assert len(calls[1]["statements"]) == 3
    assert not store._deferred
    assert not conn.in_transaction


def test_busy_counter_batch_retries_complete_plan_without_retained_tx(tmp_path, monkeypatch):
    import threading
    from hermes_cli.observability.shared_metrics import CLIENT_ACTIVE_METRIC

    store, conn, calls = _batch_store(tmp_path, monkeypatch, [])
    store._deferred = []
    store._deferred_lock = threading.Lock()
    store._drain_at_exit = True
    resource = {"hermes_version": "0.1.0", "os_family": "linux", "architecture": "x86_64",
                "install_method": "git"}
    post = conn._post

    def busy(path, payload, **kwargs):
        assert path == "/exec"
        raise StoreUnavailable("busy")

    monkeypatch.setattr(conn, "_post", busy)
    store.record_counter(CLIENT_ACTIVE_METRIC, {}, resource)
    assert len(store._deferred) == 1
    monkeypatch.setattr(conn, "_post", post)
    store.record_counter(CLIENT_ACTIVE_METRIC, {}, resource)
    assert not store._deferred
    assert len(calls) == 1
    assert len(calls[0]["statements"]) == 3
    assert not conn.in_transaction


def test_mixed_deferred_plan_keeps_rmw_callback_inside_same_writer(tmp_path):
    from tests._fixtures.shared_metrics_store import SharedMetricsStore

    store = SharedMetricsStore(tmp_path / "metrics.sqlite3", tmp_path / "outbox")
    # A SQL plan followed by a callback must not commit the first part independently.
    def fail(connection):
        assert connection.execute("SELECT value FROM telemetry_state WHERE key='probe'").fetchone()[0] == "new"
        raise ValueError("abort whole plan")

    with pytest.raises(ValueError, match="abort whole plan"):
        store._run_pending([("INSERT INTO telemetry_state(key,value) VALUES ('probe','new')", ()), fail])
    with store._connection() as connection:
        assert connection.execute("SELECT value FROM telemetry_state WHERE key='probe'").fetchone() is None


def test_commit_failure_poisoned_connection_is_not_replayed():
    conn = aurora.Connection(PrimaryConfig("http://127.0.0.1:1", "token", "metrics-home-test"))
    calls = []

    def post(path, payload, **kwargs):
        calls.append(path)
        if path == "/tx/begin":
            return {"tx_id": "test-tx"}
        if path.endswith("/commit"):
            raise StoreUnavailable("lost commit reply")
        return {"columns": [], "rows": [], "rowcount": 0}

    conn._post = post
    conn.execute("BEGIN IMMEDIATE")
    with pytest.raises(StoreUnavailable):
        conn.execute("COMMIT")
    with pytest.raises(PermanentStoreError):
        conn.execute("SELECT 1")
    assert calls.count("/tx/begin") == 1

@pytest.mark.parametrize("daily", [False, True])
def test_latch_public_operation_is_one_atomic_wire_batch(tmp_path, monkeypatch, daily):
    from contextlib import contextmanager
    from datetime import datetime, UTC
    from tests._fixtures.shared_metrics_store import SharedMetricsStore

    oracle = SharedMetricsStore(tmp_path / "oracle.sqlite3", tmp_path / "outbox")
    store = object.__new__(shared_metrics.SharedMetricsStore)
    calls = []
    resource = {"hermes_version": "0.1.0", "os_family": "linux", "architecture": "x86_64",
                "install_method": "git"}
    now = datetime(2026, 12, 12, tzinfo=UTC)
    monkeypatch.setattr(shared_metrics, "_utc_now", lambda: now)

    @contextmanager
    def connection(**kwargs):
        conn = aurora.Connection(PrimaryConfig("http://127.0.0.1:1", "token", "metrics-home-test"))

        def post(path, payload, **kwargs):
            assert path == "/exec", "latch must not retain an HTTP transaction"
            assert not payload["read_only"]
            calls.append(payload)
            with oracle._connection() as db:
                results = []
                for statement in payload["statements"]:
                    cursor = db.execute(statement["sql"], statement["params"])
                    columns = [item[0] for item in cursor.description] if cursor.description else []
                    results.append({"columns": columns, "rows": [list(row) for row in cursor.fetchall()],
                                    "rowcount": cursor.rowcount})
                return {"results": results}

        conn._post = post
        try:
            with conn:
                yield conn
        finally:
            conn.close()

    monkeypatch.setattr(store, "_connection", connection)

    def record():
        if daily:
            return store.record_counter_once_per_day(shared_metrics.CLIENT_ACTIVE_METRIC, {}, resource)
        return store.record_milestone("first_task_success", "1d_to_7d", resource)

    assert record()
    assert not record()
    assert len(calls) == 2
    assert all(call["statements"][0]["sql"] == "BEGIN IMMEDIATE" for call in calls)
    assert [row["value"] for row in oracle.counter_snapshot()] == [1]
    with oracle._connection() as db:
        identity = db.execute("SELECT value FROM telemetry_state WHERE key='install_id'").fetchone()[0]
    if daily:
        now = datetime(2026, 12, 13, tzinfo=UTC)
        assert record()
        assert not record()
        assert len(oracle.counter_snapshot()) == 2
    with oracle._connection() as db:
        assert db.execute("SELECT value FROM telemetry_state WHERE key='install_id'").fetchone()[0] == identity


@pytest.mark.parametrize("daily", [False, True])
def test_latch_batch_rolls_back_identity_and_counter_on_final_statement_error(tmp_path, monkeypatch, daily):
    from tests._fixtures.shared_metrics_store import SharedMetricsStore

    store = SharedMetricsStore(tmp_path / "oracle.sqlite3", tmp_path / "outbox")
    resource = {"hermes_version": "0.1.0", "os_family": "linux", "architecture": "x86_64",
                "install_method": "git"}
    with store._connection() as db:
        db.execute("CREATE TRIGGER fail_latch BEFORE INSERT ON telemetry_state "
                   "WHEN NEW.key != 'install_id' BEGIN SELECT RAISE(ABORT, 'latch failure'); END")
    with pytest.raises(sqlite3.IntegrityError, match="latch failure"):
        store._record_latched_counter("probe", "today", shared_metrics.CLIENT_ACTIVE_METRIC,
                                      {}, resource, "2026-12-12", daily=daily)
    assert store.counter_snapshot() == []
    with store._connection() as db:
        assert db.execute("SELECT value FROM telemetry_state WHERE key='install_id'").fetchone() is None
        assert db.execute("SELECT value FROM telemetry_state WHERE key='probe'").fetchone() is None

@pytest.mark.parametrize("daily", [False, True])
def test_concurrent_latch_batches_have_exactly_one_winner(tmp_path, daily):
    import concurrent.futures
    import threading
    from tests._fixtures.shared_metrics_store import SharedMetricsStore

    stores = [SharedMetricsStore(tmp_path / "metrics.sqlite3", tmp_path / "outbox") for _ in range(8)]
    barrier = threading.Barrier(len(stores))
    resource = {"hermes_version": "0.1.0", "os_family": "linux", "architecture": "x86_64",
                "install_method": "git"}

    def record(store):
        barrier.wait(timeout=10)
        return store._record_latched_counter("race", "today", shared_metrics.CLIENT_ACTIVE_METRIC,
                                             {}, resource, "2026-12-12", daily=daily)

    with concurrent.futures.ThreadPoolExecutor(max_workers=len(stores)) as executor:
        assert sum(executor.map(record, stores)) == 1
    assert [row["value"] for row in stores[0].counter_snapshot()] == [1]


def test_latch_lost_batch_reply_is_not_retried(tmp_path, monkeypatch):
    store, conn, calls = _batch_store(tmp_path, monkeypatch, [])
    original = conn._post

    def lost_reply(path, payload, **kwargs):
        original(path, payload, **kwargs)
        raise StoreUnavailable("unknown batch outcome")

    conn._post = lost_reply
    resource = {"hermes_version": "0.1.0", "os_family": "linux", "architecture": "x86_64",
                "install_method": "git"}
    with pytest.raises(StoreUnavailable, match="unknown batch outcome"):
        store.record_counter_once_per_day(shared_metrics.CLIENT_ACTIVE_METRIC, {}, resource)
    assert len(calls) == 1
