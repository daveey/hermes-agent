"""Freshness veto for an external poll's wake; never grants execution authority."""
from __future__ import annotations

import sqlite3


def current(conn: sqlite3.Connection, task_id: str) -> bool:
    """A lagging primary must not manufacture a wake from a superseded park.

    This read is outside the local writer. The caller still rechecks its local
    park under that writer; ordinary Board lifecycle/lease fences remain final.
    Unsynced stores retain their local-only contract. Unavailable evidence holds
    the poll for the next sweep rather than guessing from a stale replica.
    """
    from hermes_cli import kanban_db_sync as sync
    state = sync.sync_state(conn)
    if not state or state.get('mode') == 'off':
        return True
    if conn.in_transaction:
        return False  # no HTTP while holding a SQLite reservation
    from hermes_cli import kanban_sync_client as client
    local = conn.execute("SELECT sync_version FROM tasks WHERE id=?", (task_id,)).fetchone()
    if local is None or local[0] is None:
        return False  # wait for the park's ordinary publication/ACK
    try:
        hub = client.Hub(client.load_identity())
        reply = hub.row_evidence(state['board_id'], 'tasks', task_id)
        row = reply.get('row') if isinstance(reply, dict) else None
    except (client.HubError, client.SyncUnavailable, OSError, ValueError):
        return False
    return (isinstance(row, dict) and row.get('status') == 'scheduled'
            and type(row.get('version')) is int and row['version'] == local[0])
