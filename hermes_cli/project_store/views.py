"""Revision-gated project display snapshots; never used for routing or writes.

Only the Aurora display consumers opt in. A cache hit still validates the scoped
observation (CP coalesces it for at most two seconds). Snapshot misses batch all
rows through the typed snapshot endpoint, rather than sending SQL over HTTP.
"""
from __future__ import annotations

import copy
import hashlib
import threading
from collections import OrderedDict

from hermes_cli import projects_db
from hermes_cli.project_store.aurora import Connection

_lock = threading.RLock()
_snapshots: OrderedDict[tuple, tuple[int, dict]] = OrderedDict()


def invalidate() -> None:
    """Local UI mutations need read-your-writes despite a lagging CP observation."""
    with _lock:
        _snapshots.clear()


def _snapshot(conn: Connection) -> tuple[int, dict]:
    # The server returns rows and revision from one repeatable-read transaction.
    snapshot = conn.display_snapshot()
    value = snapshot["revision"]
    if type(value) is not int or value < 0:
        raise ValueError("Invalid Aurora projects snapshot revision")
    return value, {"projects": snapshot["projects"], "active_id": snapshot["active_id"]}


def payload(conn, *, include_archived: bool = False) -> dict:
    """Display-only payload, with scope/auth isolation and caller-owned return values.

    SQLite and active transactions retain fresh source reads. Failed observations
    propagate, never silently reuse stale rows or a revoked credential's snapshot.
    """
    if not isinstance(conn, Connection) or conn.in_transaction:
        return {"projects": [p.to_dict() for p in projects_db.list_projects(
                    conn, include_archived=include_archived)],
                "active_id": projects_db.get_active_id(conn)}
    key = (conn.url, conn.profile, hashlib.sha256(conn.token.encode()).digest())
    with _lock:
        revision = conn.observed_revision()
        cached = _snapshots.get(key)
        if cached is None or cached[0] != revision:
            cached = _snapshot(conn)
            _snapshots[key] = cached
            while len(_snapshots) > 128:
                _snapshots.popitem(last=False)
        _snapshots.move_to_end(key)
        result = copy.deepcopy(cached[1])
    if not include_archived:
        result["projects"] = [p for p in result["projects"] if not p["archived"]]
    return result