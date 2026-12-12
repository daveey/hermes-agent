"""Rolling interval latches keep Python timestamp semantics without retained HTTP transactions."""
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta

import pytest

from cron.storage.config import PrimaryConfig
from hermes_cli.observability import shared_metrics as metrics
from hermes_cli.observability.metrics_store.aurora import Connection
from persistence.core.errors import StoreUnavailable
from tests._fixtures.shared_metrics_store import SharedMetricsStore

RESOURCE = {"hermes_version": "0.1.0", "os_family": "linux", "architecture": "x86_64",
            "install_method": "git"}
NOW = datetime(2026, 12, 12, tzinfo=UTC)
KEY = metrics._ACTIVE_INSTALL_STATE_KEY


@pytest.fixture
def wired(tmp_path, monkeypatch):
    oracle = SharedMetricsStore(tmp_path / "metrics.sqlite3", tmp_path / "outbox")
    store = object.__new__(metrics.SharedMetricsStore)
    calls = []
    hook = {"before_write": None, "lose_reply": False}
    monkeypatch.setattr(metrics, "_utc_now", lambda: NOW)

    @contextmanager
    def connection(**kwargs):
        conn = Connection(PrimaryConfig("http://127.0.0.1:1", "token", "metrics-home-test"))

        def post(path, payload, **kwargs):
            assert path == "/exec", "interval latch must not retain a server transaction"
            calls.append(payload)
            if not payload["read_only"] and hook["before_write"]:
                hook["before_write"]()
            with oracle._connection() as db:
                results = []
                for statement in payload["statements"]:
                    cursor = db.execute(statement["sql"], statement["params"])
                    columns = [item[0] for item in cursor.description] if cursor.description else []
                    results.append({"columns": columns, "rows": [list(row) for row in cursor.fetchall()],
                                    "rowcount": cursor.rowcount})
            if not payload["read_only"] and hook["lose_reply"]:
                raise StoreUnavailable("unknown interval outcome")
            return {"results": results}

        conn._post = post
        with conn:
            yield conn

    monkeypatch.setattr(store, "_connection", connection)
    return store, oracle, calls, hook


def set_stamp(oracle, value):
    with oracle._connection() as db:
        db.execute("INSERT INTO telemetry_state(key,value) VALUES (?,?) ON CONFLICT(key) "
                   "DO UPDATE SET value=excluded.value", (KEY, value))


def stamp(oracle):
    with oracle._connection() as db:
        return db.execute("SELECT value FROM telemetry_state WHERE key=?", (KEY,)).fetchone()[0]


@pytest.mark.parametrize("previous,expected,write", [
    (None, True, True), ("invalid", True, True), ("2026-12-10T00:00:00", True, True),
    ("2026-12-11T00:00:00Z", True, True), ("2026-12-11T01:00:00+01:00", True, True),
    ("2026-12-11T00:00:01Z", False, False), ("2026-12-12T00:00:00Z", False, False),
    ("2026-12-13T00:00:00Z", False, True),
])
def test_interval_timestamp_semantics_and_wire_boundary(wired, previous, expected, write):
    store, oracle, calls, _ = wired
    if previous is not None:
        set_stamp(oracle, previous)
    assert store.record_client_active(RESOURCE) is expected
    assert [call["read_only"] for call in calls] == ([True, False] if write else [True])
    assert [row["value"] for row in oracle.counter_snapshot()] == ([1] if expected else [])
    assert stamp(oracle) == (metrics._isoformat(NOW) if write else previous)
    with oracle._connection() as db:
        identity = db.execute("SELECT value FROM telemetry_state WHERE key='install_id'").fetchone()
    assert (identity is not None) is expected
    calls.clear()
    assert not store.record_client_active(RESOURCE)
    assert [call["read_only"] for call in calls] == [True]


@pytest.mark.parametrize("previous", [None, "invalid", "2026-12-13T00:00:00Z"])
def test_competing_winner_invalidates_identity_counter_and_clock_correction(wired, previous):
    store, oracle, calls, hook = wired
    if previous is not None:
        set_stamp(oracle, previous)

    def winner():
        hook["before_write"] = None
        set_stamp(oracle, metrics._isoformat(NOW - timedelta(hours=1)))

    hook["before_write"] = winner
    assert not store.record_client_active(RESOURCE)
    assert [call["read_only"] for call in calls] == [True, False, True]
    assert oracle.counter_snapshot() == []
    assert stamp(oracle) == metrics._isoformat(NOW - timedelta(hours=1))
    with oracle._connection() as db:
        assert db.execute("SELECT value FROM telemetry_state WHERE key='install_id'").fetchone() is None


def test_interval_lost_ack_is_not_reread_or_replayed(wired):
    store, oracle, calls, hook = wired
    hook["lose_reply"] = True
    with pytest.raises(StoreUnavailable, match="unknown interval outcome"):
        store.record_client_active(RESOURCE)
    assert [call["read_only"] for call in calls] == [True, False]
    assert [row["value"] for row in oracle.counter_snapshot()] == [1]


def test_interval_batch_failure_rolls_back_identity_and_counter(wired):
    store, oracle, _, _ = wired
    import sqlite3
    with oracle._connection() as db:
        db.execute("CREATE TRIGGER fail_interval BEFORE INSERT ON telemetry_state "
                   "WHEN NEW.key='client_active_recorded_at' BEGIN SELECT RAISE(ABORT, 'interval failure'); END")
    with pytest.raises(sqlite3.IntegrityError, match="interval failure"):
        store.record_client_active(RESOURCE)
    assert oracle.counter_snapshot() == []
    with oracle._connection() as db:
        assert db.execute("SELECT value FROM telemetry_state WHERE key='install_id'").fetchone() is None


def test_interval_contention_is_bounded(wired):
    store, oracle, calls, hook = wired
    tick = iter(range(8))
    hook["before_write"] = lambda: set_stamp(oracle, f"invalid-{next(tick)}")
    with pytest.raises(StoreUnavailable, match="interval latch contention"):
        store.record_client_active(RESOURCE)
    assert len(calls) == 16
    assert oracle.counter_snapshot() == []
