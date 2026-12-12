"""Consent parity and wire custody: no retained transaction, no uncertain replay."""
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta

import pytest

from cron.storage.config import PrimaryConfig
from hermes_cli.observability.metrics_store.aurora import Connection
from hermes_cli.observability.shared_metrics_sender import reconcile_send_consent
from persistence.core.errors import StoreUnavailable
from tests._fixtures.metrics_consent_original import reconcile as original
from tests._fixtures.shared_metrics_store import SharedMetricsStore

NOW = datetime(2026, 12, 12, tzinfo=UTC)


@pytest.fixture
def wired(tmp_path):
    store = SharedMetricsStore(tmp_path / "metrics.sqlite3", tmp_path / "outbox")
    calls, hook = [], {"before_write": None, "lose_reply": False}

    @contextmanager
    def connection():
        conn = Connection(PrimaryConfig("http://127.0.0.1:1", "token", "metrics-test"))

        def post(path, payload, **kwargs):
            assert path == "/exec", "consent must not retain a server transaction"
            calls.append(payload)
            if not payload["read_only"] and hook["before_write"]:
                hook["before_write"]()
            with store._connection() as db:
                results = []
                for statement in payload["statements"]:
                    cursor = db.execute(statement["sql"], statement["params"])
                    results.append({"columns": [x[0] for x in cursor.description] if cursor.description else [],
                                    "rows": [list(row) for row in cursor.fetchall()], "rowcount": cursor.rowcount})
            if not payload["read_only"] and hook["lose_reply"]:
                raise StoreUnavailable("unknown consent outcome")
            return {"results": results}

        conn._post = post
        with conn:
            yield conn
    return store, connection, calls, hook


def snapshot(store):
    with store._connection() as db:
        return ([tuple(row) for row in db.execute("SELECT name,stamp FROM consent_marks ORDER BY name")],
                [tuple(row) for row in db.execute("SELECT rowid,* FROM send_consent_windows ORDER BY rowid")])


@pytest.mark.parametrize("events", [
    [(True, 0), (True, 10), (False, 20), (True, 30)],
    [(False, 0), (True, 0), (False, -10)],
    [(True, 0), (True, 1000000), (False, 30)],
    [(True, 0), (True, -100), (False, -200)],
    [(False, 0), (False, 0), (True, 0), (True, 0)],
])
def test_original_transaction_parity(wired, tmp_path, events):
    store, connection, calls, _ = wired
    oracle = SharedMetricsStore(tmp_path / "original.sqlite3", tmp_path / "original-outbox")
    for target in (store, oracle):
        with target._connection() as db:
            db.execute("INSERT INTO consent_marks VALUES ('data', ?)", ("2026-12-13T00:00:00Z",))
    for enabled, seconds in events:
        now = NOW + timedelta(seconds=seconds)
        with oracle._write() as db:
            original(db, enabled, now=now)
        with connection() as db:
            reconcile_send_consent(db, enabled, now=now)
        assert snapshot(store) == snapshot(oracle)
    assert [p["read_only"] for p in calls] == [True, False] * len(events)


def test_competing_observation_invalidates_whole_plan(wired):
    store, connection, calls, hook = wired

    def winner():
        hook["before_write"] = None
        with store._write() as db:
            original(db, True, now=NOW + timedelta(seconds=20))
    hook["before_write"] = winner
    with connection() as db:
        reconcile_send_consent(db, False, now=NOW)
    assert [p["read_only"] for p in calls] == [True, False, True, False]
    marks, windows = snapshot(store)
    assert marks == [("obs", "2026-12-12T00:00:20Z")]
    assert windows == [(1, "2026-12-12T00:00:20Z", "2026-12-12T00:00:20Z", "2026-12-12T00:00:00Z")]


def test_data_mark_is_read_inside_atomic_write(wired):
    store, connection, _, hook = wired
    def package():
        with store._connection() as db:
            db.execute("INSERT INTO consent_marks VALUES ('data', '2026-12-13T00:00:00Z')")
    hook["before_write"] = package
    with connection() as db:
        reconcile_send_consent(db, True, now=NOW)
    assert snapshot(store)[1] == [(1, "2026-12-13T00:00:00Z", "2026-12-13T00:00:00Z", None)]


def test_unknown_commit_not_reread_or_replayed(wired):
    store, connection, calls, hook = wired
    hook["lose_reply"] = True
    with connection() as db, pytest.raises(StoreUnavailable, match="unknown consent outcome"):
        reconcile_send_consent(db, True, now=NOW)
    assert [p["read_only"] for p in calls] == [True, False]
    assert len(snapshot(store)[1]) == 1


def test_batch_rolls_back_window_and_mark(wired):
    import sqlite3
    store, connection, _, _ = wired
    with store._connection() as db:
        db.execute("CREATE TRIGGER fail_consent BEFORE INSERT ON consent_marks "
                   "BEGIN SELECT RAISE(ABORT, 'consent failure'); END")
    with connection() as db, pytest.raises(sqlite3.IntegrityError, match="consent failure"):
        reconcile_send_consent(db, True, now=NOW)
    assert snapshot(store) == ([], [])


def test_contention_is_bounded(wired):
    store, connection, calls, hook = wired
    tick = iter(range(8))
    def winner():
        with store._connection() as db:
            db.execute("INSERT INTO consent_marks VALUES ('obs', ?) ON CONFLICT(name) "
                       "DO UPDATE SET stamp=excluded.stamp", (f"2026-12-12T00:00:{next(tick):02d}Z",))
    hook["before_write"] = winner
    with connection() as db, pytest.raises(StoreUnavailable, match="consent contention"):
        reconcile_send_consent(db, True, now=NOW)
    assert len(calls) == 16
    assert snapshot(store)[1] == []
