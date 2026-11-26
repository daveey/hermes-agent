"""Event append seam: stamp portable recovery and wake-episode evidence atomically."""
from __future__ import annotations

import json
import sqlite3
import time


def latest_event(conn: sqlite3.Connection, task_id: str, kind: str, run_id: int | None = None):
    """Newest event payload of a kind, optionally scoped to one run."""
    sql = "SELECT payload FROM task_events WHERE task_id = ? AND kind = ?"
    params = (task_id, kind)
    if run_id is not None:
        sql += " AND run_id = ?"
        params = (*params, int(run_id))
    return conn.execute(sql + " ORDER BY id DESC LIMIT 1", params).fetchone()


def append_event(conn: sqlite3.Connection, task_id: str, kind: str, payload: dict | None = None,
                 *, run_id: int | None = None) -> None:
    from hermes_cli.kanban_recovery_history import stamp
    from hermes_cli import kanban_wake_episode as episode

    from hermes_cli.kanban_run_models import stamp as stamp_models

    payload = stamp_models(conn, task_id, kind, payload, run_id)
    # Historical testimony is not a new lifecycle/wake observation.
    evidence = None
    if kind != 'run_models_attested':
        payload, evidence = episode.snapshot_event(conn, task_id, kind, payload)
    if evidence is not None:  # precedes the primary event, which stays the latest
        cur = conn.execute("INSERT INTO task_events (task_id, run_id, kind, payload, created_at) VALUES (?, ?, ?, ?, ?)", (
            task_id, run_id, episode.EVIDENCE_EVENT, json.dumps(evidence), int(time.time())))
        assert cur.lastrowid is not None
        episode.consumed(conn, task_id, cur.lastrowid)
    from hermes_cli.kanban_actionability_creation import stamp as stamp_actionability
    now = int(time.time())
    payload = stamp_actionability(conn, task_id, kind, payload, now=now)
    stamped = stamp(conn, task_id, kind, payload, run_id)
    from hermes_cli.kanban_usage_origin import local_origin
    origin = local_origin(conn, kind)
    cur = conn.execute("INSERT INTO task_events (task_id, run_id, kind, payload, created_at, origin_gateway) VALUES (?, ?, ?, ?, ?, ?)", (
        task_id, run_id, kind, json.dumps(stamped, ensure_ascii=False) if stamped else None, now, origin))
    if isinstance(payload, dict) and 'actionability_intent' in payload:
        from hermes_cli.kanban_actionability_intents import capture
        from hermes_cli import kanban_db_sync as sync
        if sync.board_mode(conn) == 'primary' and sync.sync_state(conn) is not None:
            event = conn.execute('SELECT uid FROM task_events WHERE id=?', (cur.lastrowid,)).fetchone()
            capture(conn, event[0])
    if payload is not None and "_wake_episode_v1" in payload:
        assert cur.lastrowid is not None
        episode.consumed(conn, task_id, cur.lastrowid)
