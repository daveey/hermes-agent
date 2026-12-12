"""Rollup reduction is guarded, stateless and never replayed after an unknown reply."""
from contextlib import contextmanager
import json

import pytest

from cron.storage.config import PrimaryConfig
from hermes_cli.observability.metrics_store.aurora import Connection
from persistence.core.errors import StoreUnavailable
from tests._fixtures.shared_metrics_store import SharedMetricsStore


@pytest.fixture
def wired(tmp_path):
    store = SharedMetricsStore(tmp_path / "metrics.sqlite3", tmp_path / "outbox")
    calls, hook = [], {"before": None, "lost": False}
    original_connection = store._connection

    @contextmanager
    def connection(**kwargs):
        conn = Connection(PrimaryConfig("http://127.0.0.1:1", "token", "metrics-test"))
        def post(path, payload, **kwargs):
            assert path == "/exec", "rollup retained a transaction"
            calls.append(payload)
            if not payload["read_only"] and hook["before"]:
                hook["before"]()
            with original_connection() as db:
                results = []
                for statement in payload["statements"]:
                    cursor = db.execute(statement["sql"], statement["params"])
                    results.append({"columns": [x[0] for x in cursor.description] if cursor.description else [],
                                    "rows": [list(row) for row in cursor.fetchall()], "rowcount": cursor.rowcount})
            if not payload["read_only"] and hook["lost"]:
                raise StoreUnavailable("unknown outcome")
            return {"results": results}
        conn._post = post
        with conn:
            yield conn
    store._connection = connection
    return store, calls, hook, original_connection


def reducer(seen):
    def update(state):
        seen.append(state)
        return {"n": (state or {}).get("n", 0) + 1}, []
    return update


@pytest.mark.parametrize("initial", [None, '{"n":2}', 'not-json', '[]'])
def test_state_parity_and_no_retained_transaction(wired, initial):
    store, calls, _, db = wired
    if initial is not None:
        with db() as conn:
            conn.execute("INSERT INTO telemetry_state VALUES ('rollup', ?)", (initial,))
    seen = []
    store.update_rollup_state("rollup", reducer(seen))
    with db() as conn:
        assert json.loads(conn.execute("SELECT value FROM telemetry_state WHERE key='rollup'").fetchone()[0]) == {
            "n": 3 if initial == '{"n":2}' else 1}
    assert [p["read_only"] for p in calls] == [True, False]
    assert len(seen) == 1


def test_acknowledged_miss_reduces_winning_state(wired):
    store, calls, hook, db = wired
    def winner():
        hook["before"] = None
        with db() as conn:
            conn.execute("INSERT INTO telemetry_state VALUES ('rollup', '{\"n\":10}')")
    hook["before"] = winner
    seen = []
    store.update_rollup_state("rollup", reducer(seen))
    assert seen == [None, {"n": 10}]
    assert [p["read_only"] for p in calls] == [True, False, True, False]


def test_lost_reply_never_reduces_or_writes_again(wired):
    store, calls, hook, db = wired
    hook["lost"] = True
    seen = []
    with pytest.raises(StoreUnavailable, match="unknown outcome"):
        store.update_rollup_state("rollup", reducer(seen))
    store.drain_deferred()
    assert len(seen) == 1
    assert [p["read_only"] for p in calls] == [True, False]
    with db() as conn:
        assert conn.execute("SELECT value FROM telemetry_state WHERE key='rollup'").fetchone()[0] == '{"n":1}'


def test_bounded_contention(wired):
    store, calls, hook, db = wired
    tick = iter(range(8))
    def winner():
        with db() as conn:
            conn.execute("INSERT INTO telemetry_state VALUES ('rollup', ?) ON CONFLICT(key) "
                         "DO UPDATE SET value=excluded.value", (json.dumps({"n": next(tick)}),))
    hook["before"] = winner
    seen = []
    with pytest.raises(StoreUnavailable, match="rollup contention"):
        store.update_rollup_state("rollup", reducer(seen))
    assert len(seen) == 8
    assert len(calls) == 16


RESOURCE = {"hermes_version": "0.1.0", "os_family": "linux", "architecture": "x86_64", "install_method": "git"}


def test_original_counter_and_state_parity(wired, tmp_path):
    from tests._fixtures.metrics_rollup_original import update_rollup as original
    store, _, _, db = wired
    oracle = SharedMetricsStore(tmp_path / "original.sqlite3", tmp_path / "original-outbox")
    for open_db in (db, oracle._connection):
        with open_db() as conn:
            conn.execute("INSERT INTO telemetry_state VALUES ('install_id', 'fixed')")
    def update(state):
        return {"n": (state or {}).get("n", 0) + 1}, [
            ("hermes.client.active", {}, RESOURCE, "2026-12-12"),
            ("hermes.client.active", {}, RESOURCE, "2026-12-12"),
            ("hermes.client.active", {"rejected": "field"}, RESOURCE, "2026-12-12"),
        ]
    for _ in range(3):
        with oracle._write() as conn:
            original(oracle, conn, "rollup", update)
        store.update_rollup_state("rollup", update)
    assert store.counter_snapshot() == oracle.counter_snapshot()
    assert store.counter_snapshot()[0]["value"] == 6


def test_competing_winner_invalidates_counter_plan(wired):
    store, calls, hook, db = wired
    def winner():
        hook["before"] = None
        with db() as conn:
            conn.execute("INSERT INTO telemetry_state VALUES ('rollup', '{\"n\":10}')")
    hook["before"] = winner
    seen = []
    def update(state):
        seen.append(state)
        return {"n": (state or {}).get("n", 0) + 1}, ([] if state else [
            ("hermes.client.active", {}, RESOURCE, "2026-12-12")])
    store.update_rollup_state("rollup", update)
    assert seen == [None, {"n": 10}]
    assert store.counter_snapshot() == []
    with db() as conn:
        assert conn.execute("SELECT value FROM telemetry_state WHERE key='install_id'").fetchone() is None
    assert [p["read_only"] for p in calls[:4]] == [True, False, True, False]


def test_atomic_rollback_of_counters_and_state(wired):
    import sqlite3
    store, _, _, db = wired
    with db() as conn:
        conn.execute("CREATE TRIGGER fail_rollup BEFORE INSERT ON telemetry_state WHEN NEW.key='rollup' "
                     "BEGIN SELECT RAISE(ABORT, 'rollup failure'); END")
    with pytest.raises(sqlite3.IntegrityError, match="rollup failure"):
        store.update_rollup_state("rollup", lambda state: ({"n": 1}, [
            ("hermes.client.active", {}, RESOURCE, "2026-12-12")]))
    assert store.counter_snapshot() == []
    with db() as conn:
        assert conn.execute("SELECT * FROM telemetry_state WHERE key='install_id'").fetchone() is None


def test_committed_prefix_is_not_replayed_on_later_busy(wired):
    store, _, _, db = wired
    def busy(conn):
        raise StoreUnavailable("busy")
    pending = [("INSERT INTO telemetry_state VALUES ('prefix', 'committed')", ()), busy]
    with pytest.raises(StoreUnavailable, match="busy"):
        store._run_pending(pending)
    assert pending == [busy]
    with db() as conn:
        assert conn.execute("SELECT value FROM telemetry_state WHERE key='prefix'").fetchone()[0] == 'committed'
