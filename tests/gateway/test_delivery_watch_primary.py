"""Primary queues must wake the between-tick drain without touching SQLite files."""
from __future__ import annotations

import sqlite3
import threading

import pytest

from cron import delivery_queue
from cron.storage.connection import Connection
from gateway.run_delivery_queue_watch import DeliveryQueueWatch
from hermes_constants import reset_hermes_home_override, set_hermes_home_override


def _activate(home):
    import json
    from cron.storage.config import primary_config
    config = primary_config(home)
    assert config is not None
    (home / "cron-aurora-primary.json").write_text(json.dumps({"version": 1, "scope": config.scope}))


@pytest.fixture
def remote_queue(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setenv("HERMES_AURORA_PRIMARY", "1")
    monkeypatch.setenv("HERMES_AURORA_CP_URL", "http://127.0.0.1:1")
    monkeypatch.setattr(delivery_queue, "DELIVERY_DB", None)
    _activate(home)
    databases, requests = {}, []
    lock = threading.RLock()

    def post(client, path, payload, *, timeout=30):
        scope = client.config.scope
        requests.append((scope, path, payload))
        if scope not in databases:
            db = sqlite3.connect(":memory:", isolation_level=None, check_same_thread=False)
            delivery_queue._initialize_schema(db)
            databases[scope] = db
        db = databases[scope]
        if path == "/observe":
            path = "/exec"
            payload = {"read_only": True, "statements": [{"sql":
                "SELECT execution_id FROM deliveries WHERE status='pending' ORDER BY execution_id"}]}
        if path == "/exec":
            results = []
            read_only = bool(payload.get("read_only", False))
            if not read_only:
                lock.acquire()
                db.execute("BEGIN IMMEDIATE")
            try:
                for statement in payload["statements"]:
                    sql = statement["sql"]
                    if sql == "BEGIN IMMEDIATE":
                        results.append({"columns": [], "rows": [], "rowcount": -1})
                        continue
                    cursor = db.execute(sql, statement.get("params", []))
                    results.append({
                        "columns": [c[0] for c in cursor.description or []],
                        "rows": cursor.fetchall(),
                        "rowcount": cursor.rowcount,
                    })
                if not read_only:
                    db.commit()
            except BaseException:
                if not read_only:
                    db.rollback()
                raise
            finally:
                if not read_only:
                    lock.release()
            return {"results": results}
        if path == "/tx/begin":
            lock.acquire()
            db.execute("BEGIN IMMEDIATE")
            return {"tx_id": "test-tx"}
        if path.endswith("/commit") or path.endswith("/rollback"):
            db.commit() if path.endswith("/commit") else db.rollback()
            lock.release()
            return {}
        sql = payload["sql"]
        if sql == "BEGIN IMMEDIATE":
            return {"columns": [], "rows": [], "rowcount": -1}
        cursor = db.execute(sql, payload.get("params", []))
        return {"columns": [c[0] for c in cursor.description or []],
                "rows": cursor.fetchall(), "rowcount": cursor.rowcount}

    monkeypatch.setattr(Connection, "_post", post)
    yield home, requests
    for db in databases.values():
        db.close()


def test_remote_pending_rows_wake_once_and_settle_after_drain(remote_queue):
    home, requests = remote_queue
    passes = []
    watch = DeliveryQueueWatch(lambda: [home], lambda: passes.append(
        delivery_queue.drain(lambda job, content, for_failure: None)))
    assert watch.changed() is False
    delivery_queue.enqueue("remote-1", {"id": "job"}, "hello")
    assert watch.changed() is True, "remote enqueue must wake without SQLite stamps"
    watch.drain()
    assert passes == [1]
    # A completed send can cause one empty pass, never a continuous drain loop.
    if watch.changed():
        watch.drain()
    for _ in range(5):
        assert watch.changed() is False
    assert passes in ([1], [1, 0])
    assert requests
    before = len(requests)
    assert watch.changed() is False
    assert len(requests) == before + 1, "one read-only request per idle poll, no lock/tx churn"
    assert requests[-1][1] == "/observe"
    assert not (home / "cron").exists()


def test_primary_watch_uses_each_explicit_home_not_launch_scope(remote_queue):
    home, _requests = remote_queue
    secondary = home / "profiles" / "other"
    secondary.mkdir(parents=True)
    _activate(secondary)
    launch_watch = DeliveryQueueWatch(lambda: [home], lambda: None)
    secondary_watch = DeliveryQueueWatch(lambda: [secondary], lambda: None)
    token = set_hermes_home_override(str(secondary))
    try:
        delivery_queue.enqueue("secondary-1", {"id": "job"}, "hello")
    finally:
        reset_hermes_home_override(token)
    assert launch_watch.changed() is False
    assert secondary_watch.changed() is True
    assert not list(home.rglob("*.db"))


def test_primary_outage_does_not_kill_watch_or_open_local_queue(remote_queue, monkeypatch):
    home, _requests = remote_queue
    watch = DeliveryQueueWatch(lambda: [home], lambda: None)

    def unavailable(*args, **kwargs):
        raise sqlite3.OperationalError("offline primary")

    monkeypatch.setattr(Connection, "_post", unavailable)
    assert watch.changed() is False
    assert not list(home.rglob("*.db"))


def test_one_unavailable_home_does_not_hide_another_queue(remote_queue, monkeypatch):
    home, _requests = remote_queue
    other = home / "profiles" / "healthy"
    other.mkdir(parents=True)
    _activate(other)
    watch = DeliveryQueueWatch(lambda: [home, other], lambda: None)
    original = Connection._post
    from cron.storage.config import primary_config
    config = primary_config(home)
    assert config is not None
    unavailable_scope = config.scope

    def sometimes_unavailable(client, path, payload, **kwargs):
        if client.config.scope == unavailable_scope:
            raise sqlite3.OperationalError("offline primary")
        return original(client, path, payload, **kwargs)

    monkeypatch.setattr(Connection, "_post", sometimes_unavailable)
    token = set_hermes_home_override(str(other))
    try:
        delivery_queue.enqueue("healthy-1", {"id": "job"}, "hello")
    finally:
        reset_hermes_home_override(token)
    assert watch.changed() is True
    assert watch.changed() is False


def test_wait_loop_drains_remote_enqueue_before_sixty_second_tick(remote_queue):
    home, _requests = remote_queue
    from gateway.run_delivery_queue_watch import wait_for_next_tick
    stop, drained = threading.Event(), threading.Event()
    sends = []

    def drain():
        delivery_queue.drain(lambda job, content, for_failure: sends.append(content))
        drained.set()

    watch = DeliveryQueueWatch(lambda: [home], drain)
    waiter = threading.Thread(target=wait_for_next_tick,
                              args=(stop, 60, watch, lambda label, fn: fn()))
    waiter.start()
    try:
        delivery_queue.enqueue("waiting-1", {"id": "job"}, "hello")
        assert drained.wait(5), "remote enqueue waited for the next housekeeping tick"
        assert sends == ["hello"]
    finally:
        stop.set()
        waiter.join(timeout=5)
    assert not waiter.is_alive()
    assert not list(home.rglob("*.db"))


def test_queue_observation_is_one_short_read_only_http_request(monkeypatch):
    import io
    import json
    from cron.storage.config import PrimaryConfig

    observed = []

    class Opener:
        def open(self, request, timeout):
            observed.append((request, timeout))
            return io.BytesIO(json.dumps({"results": [{"columns": ["execution_id"],
                "rows": [["pending-1"]], "rowcount": 1}]}).encode())

    monkeypatch.setattr("urllib.request.build_opener", lambda *handlers: Opener())
    conn = Connection(PrimaryConfig("http://127.0.0.1:1", "offline", "test-scope"))
    assert conn.pending_delivery_keys() == ("pending-1",)
    assert not conn.in_transaction
    conn.close()
    assert len(observed) == 1
    request, timeout = observed[0]
    assert request.full_url.endswith("/hermes_cron/observe")
    assert json.loads(request.data) == {}
    assert request.headers['X-hermes-store-scope'] == 'test-scope'
    assert timeout == 0.5


@pytest.mark.parametrize("response", [{}, {"results": []}, {"results": [{}]}, {"results": None}])
def test_malformed_observation_is_a_sqlite_error(monkeypatch, response):
    from cron.storage.config import PrimaryConfig

    monkeypatch.setattr(Connection, "_post", lambda *args, **kwargs: response)
    conn = Connection(PrimaryConfig("http://127.0.0.1:1", "offline", "test-scope"))
    with pytest.raises(sqlite3.OperationalError, match="invalid cron queue observation"):
        conn.pending_delivery_keys()
    conn.close()


def test_invalid_receipt_keeps_housekeeping_alive_without_local_fallback(remote_queue):
    home, _requests = remote_queue
    watch = DeliveryQueueWatch(lambda: [home], lambda: None)
    (home / "cron-aurora-primary.json").write_text("not-json")
    assert watch.changed() is False
    assert not list(home.rglob("*.db"))


def test_invalid_receipt_does_not_hide_healthy_home(remote_queue):
    home, _requests = remote_queue
    healthy = home / "profiles" / "healthy-after-invalid"
    healthy.mkdir(parents=True)
    _activate(healthy)
    watch = DeliveryQueueWatch(lambda: [home, healthy], lambda: None)
    (home / "cron-aurora-primary.json").write_text("not-json")
    token = set_hermes_home_override(str(healthy))
    try:
        delivery_queue.enqueue("healthy-after-invalid", {"id": "job"}, "hello")
    finally:
        reset_hermes_home_override(token)
    assert watch.changed() is True
    assert watch.changed() is False
    assert not list(home.rglob("*.db"))
