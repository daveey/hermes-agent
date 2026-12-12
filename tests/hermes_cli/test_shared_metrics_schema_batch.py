"""Live metrics startup uses the server-owned schema and one atomic HTTP cut."""
from contextlib import contextmanager

import pytest

from cron.storage.config import PrimaryConfig
from hermes_cli.observability.metrics_store.aurora import Connection
from hermes_cli.observability.shared_metrics import SharedMetricsStore as LiveStore
from persistence.core.errors import StoreUnavailable
from tests._fixtures.shared_metrics_store import SharedMetricsStore


@pytest.fixture
def wired(tmp_path):
    oracle = SharedMetricsStore(tmp_path / "metrics.sqlite3", tmp_path / "outbox")
    calls = []
    fault = {"lost": False}

    @contextmanager
    def connection(**kwargs):
        conn = Connection(PrimaryConfig("http://127.0.0.1:1", "token", "schema-test"))
        def post(path, payload, **kwargs):
            assert path == "/exec", "startup retained an HTTP transaction"
            calls.append(payload)
            with oracle._connection() as db:
                results = []
                for statement in payload["statements"]:
                    cursor = db.execute(statement["sql"], statement["params"])
                    results.append({"columns": [c[0] for c in cursor.description] if cursor.description else [],
                                    "rows": [list(r) for r in cursor.fetchall()], "rowcount": cursor.rowcount})
            if fault["lost"]:
                raise StoreUnavailable("unknown outcome")
            return {"results": results}
        conn._post = post
        with conn:
            yield conn

    live = object.__new__(LiveStore)
    live._connection = connection
    return live, oracle, calls, fault


@pytest.mark.parametrize("initial", [None, "2", "99", "1"])
def test_schema_marker_initialized_or_preserved_in_one_cut(wired, initial):
    live, oracle, calls, _ = wired
    with oracle._connection() as db:
        db.execute("DELETE FROM telemetry_state WHERE key='schema_version'")
        if initial is not None:
            db.execute("INSERT INTO telemetry_state VALUES ('schema_version', ?)", (initial,))
    if initial in (None, "2"):
        live._ensure_schema()
        live._ensure_schema()
    else:
        with pytest.raises(RuntimeError, match="Unsupported shared-metrics store schema version"):
            live._ensure_schema()
    assert len(calls) == (2 if initial in (None, "2") else 1)
    assert all(not call["read_only"] for call in calls)
    with oracle._connection() as db:
        assert db.execute("SELECT value FROM telemetry_state WHERE key='schema_version'").fetchone()[0] == (initial or "2")
        # Startup preserves counters and outbox, owned by the CP migration.
        assert db.execute("SELECT COUNT(*) FROM package_outbox").fetchone()[0] == 0


def test_lost_startup_reply_does_not_replay(wired):
    live, oracle, calls, fault = wired
    with oracle._connection() as db:
        db.execute("DELETE FROM telemetry_state WHERE key='schema_version'")
    fault["lost"] = True
    with pytest.raises(StoreUnavailable, match="unknown outcome"):
        live._ensure_schema()
    assert len(calls) == 1
    with oracle._connection() as db:
        assert db.execute("SELECT value FROM telemetry_state WHERE key='schema_version'").fetchone()[0] == "2"
