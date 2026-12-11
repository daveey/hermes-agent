"""HTTP-batching and PostgreSQL-compatibility tests for Aurora-backed cron stores."""
from __future__ import annotations

from persistence.core.errors import StoreUnavailable, PermanentStoreError

from tests.fixtures import cron_sqlite as cron_sqlite_oracle

import json
import re
import sqlite3
import threading

import pytest

from cron import delivery_queue, executions, incidents, notepad
from cron.storage.config import PrimaryConfig
from cron.storage.connection import Connection
from hermes_constants import get_hermes_home


def _activate(home):
    from cron.storage.config import primary_config

    home.mkdir(parents=True, exist_ok=True)
    config = primary_config(home)
    assert config is not None
    (home / "cron-aurora-primary.json").write_text(
        json.dumps({"version": 1, "scope": config.scope})
    )


class _MockCronBridge:
    """In-memory SQLite-backed mock of /v1/stores/pg-schema/hermes_cron/*."""

    _IS_QMARK = re.compile(r"\bIS\s+(?:NOT\s+)?\?", re.IGNORECASE)

    def __init__(self):
        self.db = sqlite3.connect(":memory:", isolation_level=None, check_same_thread=False)
        self.db.row_factory = sqlite3.Row
        cron_sqlite_oracle.executions_schema(self.db)
        cron_sqlite_oracle.incidents_schema(self.db)
        cron_sqlite_oracle.delivery_queue_schema(self.db)
        cron_sqlite_oracle.notepad_schema(self.db)
        self.lock = threading.RLock()
        self.calls: list[tuple[str, dict]] = []

    def close(self):
        self.db.close()

    def clear_calls(self):
        self.calls.clear()

    def _assert_pg_compatible(self, sql: str):
        assert not self._IS_QMARK.search(sql), (
            f"SQLite-only 'IS ?' syntax breaks PostgreSQL pg-schema bridge: {sql}"
        )

    def post(self, path: str, payload: dict, *, timeout: float = 30):
        self.calls.append((path, payload))
        if path in ("/observe", "/v1/stores/cron/pending-delivery-keys"):
            rows = self.db.execute(
                "SELECT execution_id FROM deliveries WHERE status='pending' ORDER BY execution_id").fetchall()
            if path != "/observe":
                return {"execution_ids": [row[0] for row in rows]}
            return {"results": [{"columns": ["execution_id"], "rows": [list(row) for row in rows], "rowcount": -1}]}
        if path == "/exec":
            read_only = bool(payload.get("read_only", False))
            results = []
            if not read_only:
                self.lock.acquire()
                self.db.execute("BEGIN IMMEDIATE")
            try:
                for st in payload["statements"]:
                    sql = st["sql"]
                    if sql == "BEGIN IMMEDIATE":
                        results.append({"columns": [], "rows": [], "rowcount": -1})
                        continue
                    self._assert_pg_compatible(sql)
                    cur = self.db.execute(sql, st.get("params", []))
                    results.append({
                        "columns": [c[0] for c in cur.description or []],
                        "rows": [list(r) for r in cur.fetchall()],
                        "rowcount": cur.rowcount,
                    })
                if not read_only:
                    self.db.commit()
            except BaseException:
                if not read_only:
                    self.db.rollback()
                raise
            finally:
                if not read_only:
                    self.lock.release()
            return {"results": results}
        if path == "/tx/begin":
            self.lock.acquire()
            return {"tx_id": "mock-tx"}
        if path.endswith("/commit") or path.endswith("/rollback"):
            if self.db.in_transaction:
                self.db.commit() if path.endswith("/commit") else self.db.rollback()
            self.lock.release()
            return {"ok": True}
        if path.endswith("/exec"):
            sql = payload["sql"]
            if sql == "BEGIN IMMEDIATE":
                self.db.execute("BEGIN IMMEDIATE")
                return {"columns": [], "rows": [], "rowcount": -1}
            self._assert_pg_compatible(sql)
            cur = self.db.execute(sql, payload.get("params", []))
            return {
                "columns": [c[0] for c in cur.description or []],
                "rows": [list(r) for r in cur.fetchall()],
                "rowcount": cur.rowcount,
            }
        raise AssertionError(f"unexpected path: {path}")


@pytest.fixture
def cron_bridge(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setenv("HERMES_AURORA_PRIMARY", "1")
    monkeypatch.setenv("HERMES_AURORA_CP_URL", "http://127.0.0.1:1")
    monkeypatch.setenv("HERMES_AURORA_CP_TOKEN", "test-token")
    monkeypatch.setattr(executions, "EXECUTIONS_FILE", None)
    monkeypatch.setattr(incidents, "EXECUTIONS_FILE", None)
    monkeypatch.setattr(notepad, "NOTEPAD_FILE", None)
    monkeypatch.setattr(delivery_queue, "DELIVERY_DB", None)
    _activate(home)
    bridge = _MockCronBridge()
    monkeypatch.setattr(Connection, "_post", lambda _conn, path, payload, *, timeout=30: bridge.post(path, payload, timeout=timeout))

    def send(_conn, full_url, payload, **kwargs):
        assert full_url.endswith('/cron/pending-delivery-keys')
        return _conn._post('/v1/stores/cron/pending-delivery-keys', {})

    monkeypatch.setattr(Connection, "_send_post", send)
    try:
        yield bridge
    finally:
        bridge.close()


def _paths(bridge: _MockCronBridge) -> list[str]:
    return [p for p, _ in bridge.calls]


def test_executions_single_exec_batching(cron_bridge):
    # create_execution: 1 write /exec
    cron_bridge.clear_calls()
    rec = executions.create_execution("job-1", source="scheduler")
    assert rec["status"] == "claimed"
    assert _paths(cron_bridge) == ["/exec"]
    assert cron_bridge.calls[0][1]["read_only"] is False

    # set_execution_occurrence: 1 write /exec
    cron_bridge.clear_calls()
    executions.set_execution_occurrence(rec["id"], "2026-12-04T00:00:00+00:00")
    assert _paths(cron_bridge) == ["/exec"]

    # mark_execution_handoff_pending + adopt_claimed_execution: 1 /exec each
    cron_bridge.clear_calls()
    handed = executions.mark_execution_handoff_pending(rec["id"])
    assert handed is not None and handed["handoff_pending"] == 1
    assert _paths(cron_bridge) == ["/exec"]

    cron_bridge.clear_calls()
    adopted = executions.adopt_claimed_execution(rec["id"])
    assert adopted is not None and adopted["status"] == "running"
    assert _paths(cron_bridge) == ["/exec"]

    # touch_execution_progress: 1 write /exec
    cron_bridge.clear_calls()
    assert executions.touch_execution_progress(rec["id"]) is True
    assert _paths(cron_bridge) == ["/exec"]

    # Read-only queries: 1 read_only /exec each, 0 tx/begin
    for fn in (
        lambda: executions.get_execution(rec["id"]),
        lambda: executions.list_executions(job_id="job-1"),
        lambda: executions.latest_execution("job-1"),
        lambda: executions.live_inflight_execution("job-1"),
        lambda: executions.live_executions(["job-1"]),
        lambda: executions.latest_executions(["job-1"]),
        lambda: executions.execution_owner_live(rec["id"], "job-1"),
    ):
        cron_bridge.clear_calls()
        fn()
        assert _paths(cron_bridge) == ["/exec"]
        assert cron_bridge.calls[0][1]["read_only"] is True

    # finish_execution: 1 write /exec
    cron_bridge.clear_calls()
    finished = executions.finish_execution(rec["id"], success=True, delivery_outcome="queued")
    assert finished is not None and finished["status"] == "completed"
    assert _paths(cron_bridge) == ["/exec"]

    # settle_delivery_outcome: 1 write /exec
    cron_bridge.clear_calls()
    assert executions.settle_delivery_outcome(rec["id"], "delivered") is True
    assert _paths(cron_bridge) == ["/exec"]

    # record_missed_occurrences: 1 write /exec
    cron_bridge.clear_calls()
    missed = executions.record_missed_occurrences("job-1", count=2, first_instant=None, detail="sleep")
    assert missed is not None and missed["status"] == "missed"
    assert _paths(cron_bridge) == ["/exec"]

    # mark_execution_running + give_up_execution: 1 write /exec each
    rec2 = executions.create_execution("job-2", source="manual")
    cron_bridge.clear_calls()
    running = executions.mark_execution_running(rec2["id"])
    assert running is not None and running["status"] == "running"
    assert _paths(cron_bridge) == ["/exec"]

    cron_bridge.clear_calls()
    assert executions.give_up_execution(rec2["id"], reason="gave up") is True
    assert _paths(cron_bridge) == ["/exec"]


@pytest.mark.parametrize(
    "handoff_started_at,progress_at",
    [
        (None, None),
        (1000.0, None),
        (None, "2026-12-03T00:00:00+00:00"),
        (1000.0, "2026-12-03T00:00:00+00:00"),
    ],
)
def test_recover_interrupted_executions_avoids_is_qmark_and_batches(
    cron_bridge, monkeypatch, handoff_started_at, progress_at
):
    # Idle sweep: 1 read-only /exec, 0 tx/begin
    cron_bridge.clear_calls()
    assert executions.recover_interrupted_executions() == 0
    assert _paths(cron_bridge) == ["/exec"]
    assert cron_bridge.calls[0][1]["read_only"] is True

    # Insert a dead-owner row with the parametrized nullable columns
    cron_bridge.db.execute(
        """INSERT INTO executions
           (id, job_id, source, process_id, pid, process_started_at,
            status, handoff_pending, handoff_started_at, claimed_at, progress_at)
           VALUES (?, 'job-dead', 'scheduler', 'dead-proc', 999999, 12345,
                   'running', 0, ?, '2026-12-03T00:00:00+00:00', ?)""",
        ("exec-dead", handoff_started_at, progress_at),
    )
    monkeypatch.setattr(executions, "_owner_is_live", lambda pid, started: False)

    cron_bridge.clear_calls()
    changed = executions.recover_interrupted_executions()
    assert changed == 1
    # 1 read-only SELECT + 1 batched write /exec (0 tx/begin, 0 IS ? syntax)
    assert _paths(cron_bridge) == ["/exec", "/exec"]
    assert cron_bridge.calls[0][1]["read_only"] is True
    assert cron_bridge.calls[1][1]["read_only"] is False

    row = executions.get_execution("exec-dead")
    assert row is not None and row["status"] == "unknown"


def test_delivery_queue_idle_reads_use_single_read_only_exec(cron_bridge):
    cron_bridge.clear_calls()
    assert delivery_queue.get_status("missing-id") is None
    assert _paths(cron_bridge) == ["/exec"]
    assert cron_bridge.calls[0][1]["read_only"] is True

    cron_bridge.clear_calls()
    assert delivery_queue.recover_abandoned() == 0
    assert _paths(cron_bridge) == ["/exec"]
    assert cron_bridge.calls[0][1]["read_only"] is True

    cron_bridge.clear_calls()
    assert delivery_queue.claim_next() is None
    assert _paths(cron_bridge) == ["/v1/stores/cron/pending-delivery-keys"]


def test_delivery_claim_rechecks_positive_stale_hint_in_atomic_batch(cron_bridge, monkeypatch):
    monkeypatch.setattr(Connection, "pending_delivery_keys", lambda self: ("already-claimed",))
    cron_bridge.clear_calls()
    assert delivery_queue.claim_next() is None
    assert _paths(cron_bridge) == ["/exec"]
    batch = cron_bridge.calls[0][1]
    assert batch["read_only"] is False
    assert len(batch["statements"]) == 2
    assert batch["statements"][0] == {"sql": "BEGIN IMMEDIATE", "params": []}
    assert "status='pending'" in batch["statements"][1]["sql"]
    assert "RETURNING" in batch["statements"][1]["sql"]


def test_delivery_claim_empty_hint_only_defers_then_fresh_claims(cron_bridge, monkeypatch):
    # Queue a real row; a bounded-lag observation may defer but never loses it.
    delivery_queue.enqueue("exec-1", {"id": "job-1"}, "answer")
    with monkeypatch.context() as patch:
        patch.setattr(Connection, "pending_delivery_keys", lambda self: ())
        cron_bridge.clear_calls()
        assert delivery_queue.claim_next() is None
        assert _paths(cron_bridge) == []
    claimed = delivery_queue.claim_next()
    assert claimed["execution_id"] == "exec-1"
    assert claimed["status"] == "delivering"
    assert delivery_queue.claim_next() is None


def test_incidents_and_notepad_single_exec_batching(cron_bridge):
    inc_id, is_new = incidents.upsert_incident("job-1", "boom")
    assert is_new is True

    for fn in (
        lambda: incidents.list_incidents(),
        lambda: incidents.get_incident(inc_id),
        lambda: incidents.count_incidents(),
    ):
        cron_bridge.clear_calls()
        fn()
        assert _paths(cron_bridge) == ["/exec"]
        assert cron_bridge.calls[0][1]["read_only"] is True

    cron_bridge.clear_calls()
    assert incidents.close_incidents_for_recovered_job("job-1") == 1
    assert _paths(cron_bridge) == ["/exec"]
    assert cron_bridge.calls[0][1]["read_only"] is False

    notepad.set_note("job-1", "k1", "v1")
    for fn in (
        lambda: notepad.get_note("job-1", "k1"),
        lambda: notepad.list_notes("job-1"),
    ):
        cron_bridge.clear_calls()
        fn()
        assert _paths(cron_bridge) == ["/exec"]
        assert cron_bridge.calls[0][1]["read_only"] is True

    cron_bridge.clear_calls()
    assert notepad.delete_note("job-1", "k1") is True
    assert _paths(cron_bridge) == ["/exec"]

    cron_bridge.clear_calls()
    assert notepad.clear_notepad("job-1") == 0
    assert _paths(cron_bridge) == ["/exec"]


def test_connection_exec_batch_guards(monkeypatch):
    conn = Connection(PrimaryConfig("http://127.0.0.1:1", "tok", "scope-1"))
    monkeypatch.setattr(conn, "_post", lambda *a, **kw: {"results": []})
    with pytest.raises(StoreUnavailable, match="invalid cron control plane batch result"):
        conn.exec_one("SELECT 1", read_only=True)
    conn.close()
    with pytest.raises(PermanentStoreError):
        conn.exec_one("SELECT 1", read_only=True)
