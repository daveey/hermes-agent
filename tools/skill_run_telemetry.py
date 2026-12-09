"""Best-effort skill version evidence for the exact dispatcher-owned run.

Never infer a current run from a card alone: old workers must not annotate a
replacement attempt. Non-worker and delegated/cron skill reads are not evidence.
"""
from __future__ import annotations

import logging
import os
from pathlib import Path

from agent.delegation_context import owned_kanban_task
from hermes_cli import control_plane
from hermes_cli.aurora_kanban_common import lease_creds
from tools.skills_guard import content_hash

logger = logging.getLogger(__name__)





def record_skill_loaded(name: str, skill_path: Path) -> None:
    """Observe successful loads for the exact Aurora lease; never open a local board."""
    task_id = owned_kanban_task()
    if not task_id or not control_plane.configured_url(read_file=True):
        return
    try:
        run_id, token = lease_creds(task_id, task_id, os.environ)
        if not run_id or not token:
            return
        entry = {"name": name, "content_hash": content_hash(skill_path)}
        client = control_plane.ControlPlaneClient(timeout=3)
        client.request("POST", f"/v1/leases/{run_id}/skills", body={
            "lease_token": token, "skills_used": [entry],
        })
    except (OSError, ValueError, control_plane.ControlPlaneError):
        logger.debug("Could not record skill run evidence for %s", name, exc_info=True)
