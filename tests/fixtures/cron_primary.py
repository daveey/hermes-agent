"""Test-only scoped cron bridge transport with isolated SQLite SQL oracles."""
import sqlite3
import threading

import pytest

from cron import delivery_queue
from cron.storage.connection import Connection
from tests.fixtures import cron_sqlite as cron_sqlite_oracle


def activate_cron(home):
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
    activate_cron(home)
    databases, requests = {}, []
    lock = threading.RLock()

    def post(client, path, payload, *, timeout=30):
        scope = client.config.scope
        requests.append((scope, path, payload))
        if scope not in databases:
            db = sqlite3.connect(":memory:", isolation_level=None, check_same_thread=False)
            cron_sqlite_oracle.delivery_queue_schema(db)
            cron_sqlite_oracle.notepad_schema(db)
            cron_sqlite_oracle.incidents_schema(db)
            cron_sqlite_oracle.executions_schema(db)
            databases[scope] = db
        db = databases[scope]
        if path in ("/observe", "/v1/stores/cron/pending-delivery-keys"):
            if path != "/observe":
                rows = db.execute("SELECT execution_id FROM deliveries WHERE status='pending' ORDER BY execution_id").fetchall()
                return {"execution_ids": [row[0] for row in rows]}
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

    original_send = Connection._send_post

    def send(client, full_url, payload, **kwargs):
        if full_url.endswith('/v1/stores/cron/pending-delivery-keys'):
            return client._post('/v1/stores/cron/pending-delivery-keys', {})
        return original_send(client, full_url, payload, **kwargs)

    monkeypatch.setattr(Connection, "_send_post", send)
    monkeypatch.setattr(Connection, "_post", post)
    yield home, requests
    for db in databases.values():
        db.close()
