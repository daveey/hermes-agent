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