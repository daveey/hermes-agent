"""Best-effort skill version evidence for the exact dispatcher-owned run.

Never infer a current run from a card alone: old workers must not annotate a
replacement attempt. Non-worker and delegated/cron skill reads are not evidence.
"""
from __future__ import annotations

import json
import logging
import os
from pathlib import Path
import sqlite3
import time

from agent.delegation_context import owned_kanban_task
from hermes_cli import control_plane
from hermes_cli.aurora_kanban_common import lease_creds
from hermes_cli.kanban_db_connect import connect, write_txn
from tools.skills_guard import content_hash
from tools.skill_run_fields import held_out_for_card

logger = logging.getLogger(__name__)


def record_local(conn, task_id: str, run_id: int, claim_lock: str, entry: dict) -> bool:
    with write_txn(conn):
        row = conn.execute(
            "SELECT r.metadata FROM task_runs r JOIN tasks t ON t.current_run_id=r.id "
            "WHERE t.id=? AND r.task_id=? AND r.id=? AND r.claim_lock=? "
            "AND t.claim_lock=? AND r.status='running' AND r.ended_at IS NULL "
            "AND r.claim_expires > ?",
            (task_id, task_id, run_id, claim_lock, claim_lock, int(time.time())),
        ).fetchone()
        if row is None:
            return False
        metadata = json.loads(row["metadata"]) if row["metadata"] else {}
        entries = metadata.setdefault("skills_used", [])
        if entry not in entries:
            entries.append(entry)
        metadata["held_out"] = held_out_for_card(task_id)
        conn.execute("UPDATE task_runs SET metadata=? WHERE id=?", (json.dumps(metadata), run_id))
    return True


def record_skill_loaded(name: str, skill_path: Path) -> None:
    """Observe successful loads, including preloads, without changing tool output."""
    task_id = owned_kanban_task()
    if not task_id:
        return
    try:
        entry = {"name": name, "content_hash": content_hash(skill_path)}
        if control_plane.configured_url(read_file=True):
            run_id, token = lease_creds(task_id, task_id, os.environ)
            if not run_id or not token:
                return
            client = control_plane.ControlPlaneClient(timeout=3)
            client.request("POST", f"/v1/leases/{run_id}/skills", body={
                "lease_token": token, "skills_used": [entry],
            })
            return
        run_id = int(os.environ.get("HERMES_KANBAN_RUN_ID") or "0")
        claim_lock = os.environ.get("HERMES_KANBAN_CLAIM_LOCK") or ""
        if not run_id or not claim_lock:
            return
        conn = connect()
        try:
            record_local(conn, task_id, run_id, claim_lock, entry)
        finally:
            conn.close()
    except (OSError, ValueError, sqlite3.Error, control_plane.ControlPlaneError):
        logger.debug("Could not record skill run evidence for %s", name, exc_info=True)
