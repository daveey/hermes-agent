"""The ``session_events`` sideband: automated notices (MCP reloads, kanban status, system notices) recorded
against a session without writing a synthetic ``role='user'`` row into its transcript.

Events never enter ``messages``, so they never replay to the model, never shift the prompt-cache prefix and
never show as something the human typed. A client reads them per session (optionally across the compression
lineage) and acknowledges them once shown. A ``dedupe_key`` makes a re-delivered notice idempotent.
"""

from __future__ import annotations

import json
import sqlite3
import time
from typing import Any, Optional, Sequence

from tests._fixtures.persistence_sqlite._holder import StoreHolder
from tests._fixtures.persistence_sqlite.conversation._store.sessions import _LINEAGE_CTE_SQL

MAX_EVENTS_PAGE = 1000
_COLUMNS = "id, session_id, event_kind, content, metadata_json, dedupe_key, created_at, acknowledged"


def append_session_event(holder: StoreHolder, session_id: str, event_kind: str, content: str = "",
                         metadata: Optional[dict[str, Any]] = None, *, dedupe_key: Optional[str] = None,
                         created_at: Optional[float] = None) -> int:
    """Record one event and return its id; an event with the same ``(session_id, event_kind, dedupe_key)``
    already recorded is returned instead of a second row."""
    if not session_id or not event_kind:
        raise ValueError("a session event needs a session id and an event kind")
    meta_json = json.dumps(dict(metadata), ensure_ascii=False) if metadata else None
    ts = float(created_at if created_at is not None else time.time())

    def _do(conn):
        if dedupe_key:
            row = conn.execute(
                "SELECT id FROM session_events WHERE session_id = ? AND event_kind = ? AND dedupe_key = ? LIMIT 1",
                (session_id, event_kind, dedupe_key)).fetchone()
            if row is not None:
                return int(row[0])
        return int(conn.execute(
            "INSERT INTO session_events (session_id, event_kind, content, metadata_json, dedupe_key, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (session_id, event_kind, str(content or ""), meta_json, dedupe_key or None, ts)).lastrowid)

    return int(holder._execute_write(_do))


def _row_dict(row) -> dict[str, Any]:
    meta = None
    if row["metadata_json"]:
        try:
            meta = json.loads(row["metadata_json"])
        except ValueError:
            meta = None
    return {"id": int(row["id"]), "session_id": row["session_id"], "event_kind": row["event_kind"],
            "content": row["content"], "metadata": meta, "dedupe_key": row["dedupe_key"],
            "created_at": float(row["created_at"]), "acknowledged": bool(row["acknowledged"])}


def read_session_events(holder: StoreHolder, session_id: str, *, event_kind: Optional[str] = None,
                        after_id: int = 0, limit: int = 200, include_lineage: bool = True,
                        unacknowledged_only: bool = False) -> list[dict[str, Any]]:
    """Events of the session (and its compression lineage when ``include_lineage``) in id order."""
    if include_lineage:
        sql = (_LINEAGE_CTE_SQL + f" SELECT {_COLUMNS} FROM session_events "
               "WHERE session_id IN (SELECT id FROM lineage)")
        params: list[Any] = [session_id, session_id]
    else:
        sql, params = f"SELECT {_COLUMNS} FROM session_events WHERE session_id = ?", [session_id]
    if event_kind:
        sql += " AND event_kind = ?"
        params.append(event_kind)
    if after_id and after_id > 0:
        sql += " AND id > ?"
        params.append(int(after_id))
    if unacknowledged_only:
        sql += " AND acknowledged = 0"
    sql += " ORDER BY id LIMIT ?"
    params.append(max(1, min(int(limit), MAX_EVENTS_PAGE)))
    try:
        with holder._read_ctx() as conn:
            return [_row_dict(row) for row in conn.execute(sql, tuple(params)).fetchall()]
    except sqlite3.OperationalError as exc:
        if "no such table: session_events" in str(exc):
            return []  # a read-only open of a store no writer of this release has opened yet
        raise


def ack_session_events(holder: StoreHolder, session_id: str, *, event_ids: Optional[Sequence[int]] = None,
                       upto_id: Optional[int] = None) -> int:
    """Mark events acknowledged: the listed ids, else every id up to ``upto_id``, else all; returns the count."""
    def _do(conn):
        where, params = "session_id = ? AND acknowledged = 0", [session_id]
        if event_ids:
            ids = [int(i) for i in event_ids]
            where += f" AND id IN ({','.join('?' * len(ids))})"
            params.extend(ids)
        elif upto_id is not None:
            where += " AND id <= ?"
            params.append(int(upto_id))
        return int(conn.execute(f"UPDATE session_events SET acknowledged = 1 WHERE {where}", params).rowcount)

    return int(holder._execute_write(_do))