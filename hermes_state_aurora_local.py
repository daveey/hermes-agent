"""Host-local durable coordination for Aurora features without a control-plane API.

This is not a transcript cache. Separate profile gateways on the same host share
metadata, turn leases and compression locks through an auxiliary on-disk store.
No connection or SQLite FD is retained between operations. The transaction lock
covers read/modify/write, including across SessionDB instances and processes.
"""
from __future__ import annotations

import json
import sqlite3
import threading
from pathlib import Path


class AuroraLocalLock:
    def __init__(self, state_path):
        self.path = Path(state_path).with_name("aurora-coordination.db")
        self.mutex = threading.RLock()
        self.local = threading.local()

    def __enter__(self):
        self.mutex.acquire()
        depth = getattr(self.local, "depth", 0)
        if depth:
            self.local.depth += 1
            return self
        conn = None
        try:
            from hermes_constants import mkdir_under_hermes_home
            mkdir_under_hermes_home(self.path.parent)
            conn = sqlite3.connect(self.path, timeout=30)
            conn.execute("BEGIN IMMEDIATE")
            conn.execute("CREATE TABLE IF NOT EXISTS coordination (namespace TEXT, key TEXT, value TEXT NOT NULL, PRIMARY KEY(namespace,key))")
            self.local.conn = conn
            self.local.depth = 1
            return self
        except BaseException:
            if conn is not None:
                conn.close()
            self.mutex.release()
            raise

    def __exit__(self, typ, value, tb):
        self.local.depth -= 1
        try:
            if not self.local.depth:
                conn = self.local.conn
                try:
                    if typ is None:
                        conn.commit()
                    else:
                        conn.rollback()
                finally:
                    conn.close()
                    del self.local.conn
        finally:
            self.mutex.release()


class AuroraLocalMap:
    """JSON mapping whose compound operations must run under its shared lock.

    Reads return detached values: callers mutating a dict must assign it back.
    """
    def __init__(self, lock, namespace):
        self.lock = lock
        self.namespace = namespace

    def get(self, key, default=None):
        with self.lock:
            row = self.lock.local.conn.execute("SELECT value FROM coordination WHERE namespace=? AND key=?", (self.namespace, key)).fetchone()
            return default if row is None else json.loads(row[0])

    def __setitem__(self, key, value):
        with self.lock:
            self.lock.local.conn.execute("INSERT INTO coordination VALUES(?,?,?) ON CONFLICT(namespace,key) DO UPDATE SET value=excluded.value", (self.namespace, key, json.dumps(value)))

    def pop(self, key, default=None):
        with self.lock:
            value = self.get(key, default)
            self.lock.local.conn.execute("DELETE FROM coordination WHERE namespace=? AND key=?", (self.namespace, key))
            return value

    def items(self):
        with self.lock:
            rows = self.lock.local.conn.execute("SELECT key,value FROM coordination WHERE namespace=? ORDER BY key", (self.namespace,)).fetchall()
            return [(key, json.loads(value)) for key, value in rows]
