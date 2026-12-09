"""Legacy local-board retry proof. Explicit test oracle, never production authority."""
from pathlib import Path
from typing import Optional
import logging
import os
import sqlite3

import agent.kanban_turn_recovery as recovery

logger = logging.getLogger(__name__)

def worker_claim_is_live(
    *,
    task_id: Optional[str] = None,
    db_path: Optional[str] = None,
    run_id: Optional[str] = None,
    claim_lock: Optional[str] = None,
    verify_pid: bool = True,
) -> bool:
    """True when THIS process still owns a live, unexpired run/claim lease.

    Verified read-only against the dispatcher-pinned board before EVERY retry.
    All three pinned coordinates are REQUIRED — ``HERMES_KANBAN_DB``,
    ``HERMES_KANBAN_RUN_ID``, ``HERMES_KANBAN_CLAIM_LOCK`` — and compared with
    exact equality; a missing pin means there is no exact authority carrier to
    re-prove, never a fallback to ambient board state.

    The lease itself is part of the liveness contract: the canonical stale-claim
    selector (``hermes_cli/kanban_db.py::release_stale_claims``) treats
    ``status='running' AND claim_expires < now`` as stale and reclaims the task,
    and the worker-liveness path treats an expired claim as non-live. So both
    the task row AND the open run row must carry an UNEXPIRED ``claim_expires``
    (``heartbeat_claim`` extends the task expiry and mirrors it onto the active
    run row). An expired lease means mutation authority has lapsed even before
    the reconciler processes the row; a NULL expiry is not a provable live
    lease either and fails closed.

    FAIL-CLOSED: any missing coordinate, missing/unreadable DB, mismatched
    run/lock/pid, closed run, or expired lease returns False and the caller
    does not re-enter the model — an honest non-zero exit is always available,
    whereas mutating state under a released or expired claim is not recoverable.

    An owner-side (managed) worker passes its carrier explicitly from the bound
    worker frame instead of the env pins, and ``verify_pid=False`` because there
    the run's ``worker_pid`` names the dispatcher-spawned submitter, not this
    interpreter — that caller proves interpreter identity from its own
    ``worker_bound`` event.
    """
    task_id = recovery._resolve_task_id(task_id)
    if task_id is None:
        return False
    db_path = recovery._kanban_db_path() if db_path is None else (db_path.strip() or None)
    if not db_path:
        from hermes_cli.kanban_aurora_tools import aurora_tools_enabled

        if aurora_tools_enabled() or (os.environ.get("HERMES_CONTROL_PLANE_CARD_ID") or "").strip():  # health: allow HX002 -- Aurora worker daemon runtime card-id binding
            return recovery._aurora_claim_is_live(task_id, run_id=run_id)
    if not db_path or not Path(db_path).exists():
        logger.warning("kanban claim check: pinned board db %r not found — not retrying in place", db_path)
        return False
    run_id_env = str(run_id if run_id is not None else os.environ.get("HERMES_KANBAN_RUN_ID") or "").strip()
    lock_env = str(claim_lock if claim_lock is not None else os.environ.get("HERMES_KANBAN_CLAIM_LOCK") or "").strip()
    if not run_id_env or not lock_env:
        logger.warning(
            "kanban claim check: missing dispatcher-pinned run-id/claim-lock carrier "
            "— no exact authority to re-prove, not retrying in place"
        )
        return False
    now = recovery._now()
    try:
        conn = sqlite3.connect(f"{Path(db_path).absolute().as_uri()}?mode=ro", uri=True)
        try:
            conn.row_factory = sqlite3.Row
            row = conn.execute(
                "SELECT status, worker_pid, current_run_id, claim_lock, claim_expires "
                "FROM tasks WHERE id = ?",
                (task_id,),
            ).fetchone()
            if row is None:
                return False
            if (row["status"] or "") != "running":
                return False
            worker_pid = row["worker_pid"]
            if verify_pid and worker_pid is not None and int(worker_pid) != os.getpid():
                return False
            # A running task with no run pointer is not proof of a live run: the
            # dispatcher writes it on claim and clears it on release/end.
            current_run_id = row["current_run_id"]
            if current_run_id is None:
                return False
            if str(current_run_id) != run_id_env:
                return False
            if (row["claim_lock"] or "") != lock_env:
                return False
            if row["claim_expires"] is None or int(row["claim_expires"]) < now:
                return False
            run = conn.execute(
                "SELECT ended_at, worker_pid, claim_expires FROM task_runs WHERE id = ?",
                (int(current_run_id),),
            ).fetchone()
            if run is None:
                return False
            if run["ended_at"] is not None:
                return False
            run_pid = run["worker_pid"]
            if verify_pid and run_pid is not None and int(run_pid) != os.getpid():
                return False
            if run["claim_expires"] is None or int(run["claim_expires"]) < now:
                return False
            return True
        finally:
            conn.close()
    except Exception:
        logger.warning("kanban claim check failed — not retrying in place", exc_info=True)
        return False
