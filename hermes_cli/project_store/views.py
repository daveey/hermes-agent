"""Revision-gated project display snapshots; never used for routing or writes.

Only the Aurora display consumers opt in. A cache hit still validates the scoped
observation (CP coalesces it for at most two seconds). Snapshot misses batch all
rows in one read-only transaction, rather than issuing a request per project.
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
    # One statement is one MVCC cut even on a READ COMMITTED bridge. Reading
    # revision last in a multi-statement batch could stamp old rows with a new
    # revision and then keep them indefinitely. The seed retains an empty store.
    rows = conn.exec_one("""
        SELECT p.*, f.path AS folder_path, f.label AS folder_label,
               f.is_primary AS folder_primary, f.added_at AS folder_added,
               (SELECT value FROM project_meta WHERE key='active_id') AS active_id,
               (SELECT COALESCE(MAX(revision),0) FROM change_revisions) AS revision
        FROM (SELECT 1) seed
        LEFT JOIN projects p ON 1=1
        LEFT JOIN project_folders f ON f.project_id=p.id
        ORDER BY p.created_at ASC, f.is_primary DESC, f.added_at ASC
        """, read_only=True).fetchall()
    value = rows[0]["revision"]
    if type(value) is not int or value < 0:
        raise ValueError("Invalid Aurora projects snapshot revision")
    projects = {}
    for row in rows:
        if row["id"] is None:
            continue
        if row["id"] not in projects:
            projects[row["id"]] = projects_db.project_from_rows(row, []).to_dict()
        if row["folder_path"] is not None:
            projects[row["id"]]["folders"].append({
                "path": row["folder_path"], "label": row["folder_label"],
                "is_primary": bool(row["folder_primary"]), "added_at": row["folder_added"],
            })
    return value, {"projects": list(projects.values()), "active_id": rows[0]["active_id"]}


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