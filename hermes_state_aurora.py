"""Aurora Serverless v2 (PostgreSQL) primary/write-through helpers for ``SessionDB``."""

from __future__ import annotations

import queue
import sqlite3
import threading
from collections import deque
from typing import Any, Callable, Optional

from hermes_state_common import escape_like as _escape_like


class _AuroraNullCursor:
    """Empty read-only cursor returned by SessionDB._read_ctx() in HERMES_AURORA_PRIMARY=1 mode
    so un-migrated legacy SQLite table probes never open state.db or crash on None."""

    rowcount = 0
    lastrowid = None
    description: list[Any] = []

    def fetchone(self):
        return None

    def fetchall(self):
        return []

    def fetchmany(self, size=None):
        return []

    def __iter__(self):
        return iter(())


class _AuroraNullConn:
    """No-op read-only connection stub for HERMES_AURORA_PRIMARY=1 defense-in-depth."""

    _is_aurora_null = True
    in_transaction = False
    total_changes = 0

    def execute(self, sql, params=()):
        return _AuroraNullCursor()

    def executemany(self, sql, seq_of_params):
        return _AuroraNullCursor()

    def set_authorizer(self, authorizer):
        return None


_AURORA_NULL_CONN = _AuroraNullConn()


def init_aurora_primary_db(
    db: Any,
    *,
    read_pool_max: int,
    read_budget_for: Callable[[Any], Any],
) -> None:
    """Initialize all standard SessionDB diagnostic/health flags in Aurora primary mode
    without opening or creating state.db on disk."""
    db._aurora_primary = True
    db._creation_site = "aurora_primary"
    db._lock = threading.Lock()
    db._read_pool: queue.LifoQueue[sqlite3.Connection] = queue.LifoQueue(maxsize=read_pool_max)
    db._read_budget = read_budget_for(db.db_path)
    db._read_permits = db._read_budget.permits
    db._read_conns_lock = threading.Lock()
    db._read_conns_closed = True
    db._read_conn_leases = {}
    db._read_open_failed_at = 0.0
    db._wal_active = False
    db._write_count = 0
    db._db_file_identity = None
    db._db_file_application_id = 0
    db._db_sidecar_identity = {}
    db._db_replaced = False
    db._db_wal_generation_lost = False
    db._retired_generation_capture = None
    db._retired_capture_lock = threading.Lock()
    db._retire_connection = None
    db._connection_pinned = False
    db._wal_lock_guard = {}
    db._db_corrupt = False
    db._db_corrupt_reason = ""
    db._fts_usermerge_floor_applied = False
    db._fts_enabled = False
    db._fts_stale = False
    db._trigram_available = False
    db._fts_unavailable_warned = False
    db._conn = None
    db._token_queue = deque()
    db._token_queue_cond = threading.Condition(threading.Lock())
    db._token_writer_thread = None
    db._token_writer_stop = False
    db._token_writer_busy = False
    db._token_atexit_hook = None
    db._shared_registry_owned = False
    db._profile_lease = None
    from hermes_state_aurora_local import AuroraLocalLock, AuroraLocalMap
    # db._lock stays an in-process lock: callers hold it across control-plane HTTP calls, so it must
    # never be the host-wide coordination transaction. Only the map compound ops below take that.
    db._lock = threading.RLock()
    db._aurora_coord = AuroraLocalLock(db.db_path)
    db._aurora_meta = AuroraLocalMap(db._aurora_coord, "state_meta")
    db._aurora_turn_leases = AuroraLocalMap(db._aurora_coord, "turn_leases")
    db._aurora_compression_locks = AuroraLocalMap(db._aurora_coord, "compression_locks")
    db._aurora_minted_keys = set()
    db._aurora_handoffs = AuroraLocalMap(db._aurora_coord, "handoffs")


def aurora_consume_route_switch_intent(db: Any, session_id: str, raw: str) -> bool:
    """Compare-and-delete the in-memory route-switch intent in Aurora primary mode."""
    key = f"route_switch_intent:{session_id}"
    with db._aurora_coord:
        if db._aurora_meta.get(key) == raw:
            db._aurora_meta.pop(key, None)
            return True
        return False


def aurora_is_kanban_owned_session(db: Any, lineage: list[str]) -> bool:
    """Check kanban ownership across *lineage* via Aurora session lookups."""
    for sid in lineage:
        row = db.get_session(sid)
        if row and (row.get("source") == "kanban" or row.get("created_source") == "kanban"):
            return True
    return False


class SessionAuroraMixin:
    """Aurora primary & write-through overrides for core SessionDB mixin methods."""

    def route_switch_intent(self, session_id: str) -> Optional[str]:
        """The committed model-switch intent for ``session_id`` (``agent.model_routing_switch_intent``)."""
        if getattr(self, "_aurora_primary", False):
            return self._aurora_meta.get(f"route_switch_intent:{session_id}")
        from agent.model_routing_switch_intent import read_on_conn
        with self._lock:
            return read_on_conn(self._conn, session_id)

    def consume_route_switch_intent(self, session_id: str, raw: str) -> bool:
        """Compare-and-delete the intent this build honoured; a newer switch survives."""
        if getattr(self, "_aurora_primary", False):
            return aurora_consume_route_switch_intent(self, session_id, raw)
        from agent.model_routing_switch_intent import consume_on_conn
        return self._execute_write(lambda conn: consume_on_conn(conn, session_id, raw))

    def get_meta(self, key: str) -> Optional[str]:
        """Read state_meta[key] on self._lock (not _read_ctx): fts_rebuild_step reads progress before its
        write transaction and a WAL reader would not see it."""
        if getattr(self, "_aurora_primary", False):
            with self._aurora_coord:
                return self._aurora_meta.get(key)
        with self._lock:
            row = self._conn.execute("SELECT value FROM state_meta WHERE key = ?", (key,)).fetchone()
        return None if row is None else row[0]

    def set_meta(self, key: str, value: str, *, cursor: Optional[sqlite3.Cursor] = None) -> None:
        """Upsert state_meta[key]; with ``cursor`` the write is inline (the caller already holds a
        transaction — nesting BEGIN IMMEDIATE would deadlock)."""
        if getattr(self, "_aurora_primary", False):
            with self._aurora_coord:
                self._aurora_meta[key] = value
            return
        sql = (
            "INSERT INTO state_meta (key, value) VALUES (?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value"
        )
        if cursor is not None:
            cursor.execute(sql, (key, value))
        else:
            self._write_sql(sql, (key, value))

    def list_meta_prefix(self, prefix: str) -> list[tuple[str, str]]:
        """``[(key, value), ...]`` for state_meta keys starting with the literal
        ``prefix`` (LIKE wildcards escaped) — e.g. ``loop:<session_id>`` rows."""
        if not prefix:
            return []
        if getattr(self, "_aurora_primary", False):
            with self._aurora_coord:
                return [(k, v) for k, v in self._aurora_meta.items() if k.startswith(prefix)]
        rows = self._read_all(
            "SELECT key, value FROM state_meta WHERE key LIKE ? ESCAPE '\\'", (_escape_like(prefix) + "%",),
        )
        return [(row[0], row[1]) for row in rows]

    def _aurora_profile_name(self, explicit: Optional[str] = None) -> str:
        """Profile name stamped on Aurora control-plane write-through requests."""
        if explicit and explicit.strip():
            return explicit.strip()
        own = self._own_profile_name()
        return own or "default"

    def _set_session_title(self, session_id: str, title: str, *, source: str) -> bool:
        """Write title to Postgres (primary mode) or local SQLite + Aurora write-through."""
        if getattr(self, "_aurora_primary", False):
            from hermes_cli.aurora_sessions import primary_upsert_session

            cleaned = self.sanitize_title(title)
            if cleaned:
                primary_upsert_session(
                    session_id,
                    profile_name=self._aurora_profile_name(),
                    title=cleaned,
                    metadata={"title_source": source},
                )
            else:
                primary_upsert_session(
                    session_id,
                    profile_name=self._aurora_profile_name(),
                    clear_title=True,
                )
            return True
        changed = super()._set_session_title(session_id, title, source=source)
        if changed:
            from hermes_cli.aurora_sessions import is_aurora_sessions_enabled, sync_upsert_session

            if is_aurora_sessions_enabled():
                cleaned = self.sanitize_title(title)
                if cleaned:
                    sync_upsert_session(
                        session_id,
                        profile_name=self._aurora_profile_name(),
                        title=cleaned,
                        metadata={"title_source": source},
                    )
                else:
                    sync_upsert_session(
                        session_id,
                        profile_name=self._aurora_profile_name(),
                        clear_title=True,
                    )
        return changed

    def get_session_title(self, session_id: str) -> Optional[str]:
        if getattr(self, "_aurora_primary", False):
            row = self.get_session(session_id)
            return row.get("title") if row else None
        return super().get_session_title(session_id)

    def flush_for_read(self) -> bool:
        if getattr(self, "_aurora_primary", False):
            return True
        return super().flush_for_read()
