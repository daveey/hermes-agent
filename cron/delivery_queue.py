"""Profile-local durable handoff for cron delivery through live gateway adapters.

A restart-safe cron worker executes outside the gateway cgroup.  It cannot own
relay/E2EE adapter objects, so it queues the final send here.  A gateway claims
each row at most once.  If that gateway dies after claiming, the outcome is
marked unknown and never retried: losing a delivery is safer than duplicating a
possibly-completed send.
"""

from __future__ import annotations

import json
import logging
import os
import threading
import uuid
from contextlib import contextmanager
from pathlib import Path
from typing import Callable, Iterator, Optional

from agent.deadline import poll_until
from agent.redact import redact_sensitive_text
from cron.executions import _owner_is_live, _process_start_time
from cron.storage import connect_primary, transaction
from cron.storage.connection import Connection
from hermes_constants import get_hermes_home
from hermes_time import now as _hermes_now

logger = logging.getLogger(__name__)

DELIVERY_DB: Optional[Path] = None
_PROCESS_ID = uuid.uuid4().hex
_lock = threading.RLock()
_ACTIVE_DELIVERIES: set[str] = set()
_TERMINAL = ("delivered", "failed", "unknown", "suppressed")
MAX_TERMINAL_DELIVERIES = 1000
DEFAULT_DELIVERY_WAIT_TIMEOUT_SECONDS = 300.0


def _prune_terminal_unlocked(conn: Connection) -> None:
    """Redact terminal payloads and retain only bounded outcome metadata."""
    conn.execute(
        """UPDATE deliveries SET job_json='{}', content=''
           WHERE status IN ('delivered','failed','unknown','suppressed')
             AND (job_json != '{}' OR content != '')"""
    )
    keep = max(0, int(MAX_TERMINAL_DELIVERIES))
    terminal_count = int(
        conn.execute(
            "SELECT COUNT(*) FROM deliveries "
            "WHERE status IN ('delivered','failed','unknown','suppressed')"
        ).fetchone()[0]
    )
    excess = terminal_count - keep
    if excess > 0:
        conn.execute(
            """INSERT OR IGNORE INTO delivery_tombstones
               (execution_id, terminal_status, finished_at)
               SELECT execution_id, status, finished_at FROM deliveries
               WHERE status IN ('delivered','failed','unknown','suppressed')
               ORDER BY julianday(finished_at), finished_at,
                        julianday(created_at), created_at, execution_id
               LIMIT ?""",
            (excess,),
        )
        conn.execute(
            """DELETE FROM deliveries WHERE execution_id IN (
                 SELECT execution_id FROM deliveries
                 WHERE status IN ('delivered','failed','unknown','suppressed')
                 ORDER BY julianday(finished_at), finished_at,
                          julianday(created_at), created_at, execution_id
                 LIMIT ?
               )""",
            (excess,),
        )


def queue_path(home: Optional[Path] = None) -> Path:
    """The queue file of ``home`` (the active home when None); a test override wins."""
    if DELIVERY_DB is not None:
        return DELIVERY_DB
    root = Path(home) if home is not None else get_hermes_home()
    return root.resolve() / "cron" / "deliveries.db"


def _path() -> Path:
    return queue_path()


def _connect() -> Connection:
    return connect_primary(_path())


@contextmanager
def _transaction() -> Iterator[Connection]:
    # Pruning is done explicitly by the paths that create terminal
    # rows (_finish / recover_abandoned / _terminalize_wait_timeout);
    # read-only polls must not pay for a full-table UPDATE + COUNT.
    with _lock, transaction(_connect()) as conn:
        yield conn


def enqueue(
    execution_id: str,
    job: dict,
    content: str,
    *,
    for_failure: bool = False,
) -> dict:
    """Persist one idempotent delivery request before the worker waits."""
    with _transaction() as conn:
        # Serialize the tombstone check and insert with retention in other
        # processes, which can move a terminal delivery into the tombstone table.
        conn.execute("BEGIN IMMEDIATE")
        tombstone = conn.execute(
            "SELECT terminal_status, finished_at FROM delivery_tombstones "
            "WHERE execution_id=?",
            (str(execution_id),),
        ).fetchone()
        if tombstone is not None:
            return {
                "execution_id": str(execution_id),
                "status": tombstone["terminal_status"],
                "finished_at": tombstone["finished_at"],
            }
        conn.execute(
            """INSERT OR IGNORE INTO deliveries
               (execution_id, job_json, content, for_failure, status, created_at)
               VALUES (?, ?, ?, ?, 'pending', ?)""",
            (
                str(execution_id),
                json.dumps(job, ensure_ascii=False, sort_keys=True),
                str(content),
                int(bool(for_failure)),
                _hermes_now().isoformat(),
            ),
        )
        row = conn.execute(
            "SELECT * FROM deliveries WHERE execution_id=?", (str(execution_id),)
        ).fetchone()
    return dict(row)


def _run_batch(conn: Connection, statements, *, read_only: bool = False):
    from cron.storage import run_batch

    return run_batch(conn, statements, read_only=read_only)


def _run_one(conn: Connection, sql: str, parameters=(), *, read_only: bool = False):
    return _run_batch(conn, [(sql, parameters)], read_only=read_only)[0]


def get_status(execution_id: str) -> Optional[dict]:
    eid = str(execution_id)
    with _transaction() as conn:
        row_cur, tomb_cur = _run_batch(
            conn,
            [
                ("SELECT * FROM deliveries WHERE execution_id=?", (eid,)),
                (
                    "SELECT execution_id, terminal_status, finished_at "
                    "FROM delivery_tombstones WHERE execution_id=?",
                    (eid,),
                ),
            ],
            read_only=True,
        )
        row = row_cur.fetchone()
        if row is not None:
            return dict(row)
        tombstone = tomb_cur.fetchone()
    if tombstone is None:
        return None
    return {
        "execution_id": tombstone["execution_id"],
        "status": tombstone["terminal_status"],
        "finished_at": tombstone["finished_at"],
        "error": None,
    }


def claim_next() -> Optional[dict]:
    """Atomically claim one pending send before touching the transport."""
    # Fast read-only probe so idle ticks do not acquire the per-scope writer lock or
    # open an interactive transaction when the queue is empty.
    with _transaction() as conn:
        # A positive observation is only a hint; the locked SELECT/CAS below owns the send.
        pending = bool(conn.pending_delivery_keys())
    if not pending:
        return None
    pid = os.getpid()
    started = _process_start_time(pid)
    # Recovery must not observe a committed claim before local registration.
    with _lock:
        with _transaction() as conn:
            # Selection and CAS run under the existing per-scope writer lock in one
            # request. No transaction token/connection survives between HTTP calls.
            # created_at carries a DST-varying offset: order by instant, not text.
            claimed = _run_one(
                conn,
                """UPDATE deliveries SET status='delivering', owner_process_id=?,
                   owner_pid=?, owner_started_at=?
                   WHERE execution_id=(
                       SELECT execution_id FROM deliveries WHERE status='pending'
                       ORDER BY julianday(created_at), created_at, execution_id LIMIT 1
                   ) AND status='pending' RETURNING *""",
                (_PROCESS_ID, pid, started),
            ).fetchone()
        if claimed is None:
            return None
        # Register only after commit acknowledgement; an uncertain claim never sends.
        _ACTIVE_DELIVERIES.add(claimed["execution_id"])
    result = dict(claimed)
    result["job"] = json.loads(result.pop("job_json"))
    return result


def _finish(execution_id: str, *, error: Optional[str], suppressed: bool = False) -> bool:
    status = "failed" if error else "suppressed" if suppressed else "delivered"
    safe_error = (
        redact_sensitive_text(str(error), force=True, redact_url_credentials=True)
        if error
        else None
    )
    with _transaction() as conn:
        cur = conn.execute(
            """UPDATE deliveries SET status=?, finished_at=?, error=?
               WHERE execution_id=? AND status='delivering'
                 AND owner_process_id=? AND owner_pid=?""",
            (
                status,
                _hermes_now().isoformat(),
                safe_error,
                execution_id,
                _PROCESS_ID,
                os.getpid(),
            ),
        )
        _prune_terminal_unlocked(conn)
    return cur.rowcount == 1


def _with_source_activity(function):
    from functools import wraps

    @wraps(function)
    def leased(*args, **kwargs):
        from cron.storage.fence import activity

        with activity(_path().parent.parent):
            return function(*args, **kwargs)

    return leased


@_with_source_activity
def recover_abandoned() -> int:
    """Fence dead delivery owners as unknown; never replay uncertain sends.

    The firer settled long ago against a ``queued`` row, so each fenced row's outcome is written
    back here (job ``delivery_failed`` + error, ledger ``failed``) instead of leaving the run at
    ``delivery_queued`` forever."""
    with _transaction() as conn:
        rows = _run_one(
            conn,
            "SELECT execution_id, job_json, owner_process_id, owner_pid, owner_started_at "
            "FROM deliveries WHERE status='delivering'",
            read_only=True,
        ).fetchall()
    to_fence: list[tuple[dict, str]] = []
    for row in rows:
        same_process = row["owner_process_id"] == _PROCESS_ID
        if same_process:
            with _lock:
                if row["execution_id"] in _ACTIVE_DELIVERIES:
                    continue
        elif _owner_is_live(int(row["owner_pid"]), row["owner_started_at"]):
            continue
        error = (
            "Gateway finished delivery but could not persist its outcome; "
            "send was not retried."
            if same_process
            else "Gateway exited during delivery; send outcome is unknown and was not retried."
        )
        to_fence.append((dict(row), error))
    if not to_fence:
        return 0
    fenced: list[tuple[Optional[str], str]] = []
    with _transaction() as conn:
        for row, error in to_fence:
            cur = conn.execute(
                """UPDATE deliveries SET status='unknown', finished_at=?, error=?
                   WHERE execution_id=? AND status='delivering'""",
                (
                    _hermes_now().isoformat(),
                    error,
                    row["execution_id"],
                ),
            )
            if cur.rowcount:
                # Read the job id now: pruning below redacts a terminal row's job_json.
                fenced.append((json.loads(row["job_json"] or "{}").get("id"), row["execution_id"]))
        if fenced:
            _prune_terminal_unlocked(conn)
    from cron.delivery_outcome import settle_quietly

    for job_id, execution_id in fenced:
        settle_quietly(job_id, execution_id)
    return len(fenced)


@_with_source_activity
def drain(
    send: Callable[[dict, str, bool], Optional[str]], *, limit: int = 20
) -> int:
    """Deliver pending rows through *send*, terminalizing every claimed row."""

    recover_abandoned()
    processed = 0
    for _ in range(max(0, limit)):
        row = claim_next()
        if row is None:
            break
        with _lock:
            _ACTIVE_DELIVERIES.add(row["execution_id"])
        try:
            try:
                error = send(
                    row["job"], row["content"], bool(row["for_failure"])
                )
            except BaseException as exc:
                error = f"{type(exc).__name__}: {exc}"
            if _finish(row["execution_id"], error=error,
                       suppressed=bool(row["job"].get("_notification_all_targets_suppressed"))):
                from cron.delivery_outcome import settle_quietly

                settle_quietly(row["job"].get("id"), row["execution_id"])
        finally:
            with _lock:
                _ACTIVE_DELIVERIES.discard(row["execution_id"])
        processed += 1
    return processed


def _terminalize_wait_timeout(execution_id: str) -> str:
    """Fence a delivery whose worker can no longer wait for confirmation.

    A row still ``pending`` was provably never attempted, so it is left queued
    for whichever gateway comes up next (a restart that includes an update can
    easily exceed the worker's wait budget).  That is a deferral, not a
    failure: report success so the job is not recorded ``delivery_failed`` for
    a message the drain will still send.  Only a row caught mid-send is
    uncertain and gets fenced ``unknown``.
    """
    now = _hermes_now().isoformat()
    uncertain_error = (
        "timed out while gateway delivery was in progress; outcome is unknown and "
        "was not retried"
    )
    with _transaction() as conn:
        row = conn.execute(
            "SELECT status FROM deliveries WHERE execution_id=?",
            (str(execution_id),),
        ).fetchone()
        if row is not None and row["status"] == "pending":
            logger.warning(
                "Cron delivery %s: no live gateway within the wait budget; "
                "left queued for the next gateway",
                execution_id,
            )
            return ""
        conn.execute(
            """UPDATE deliveries SET status='unknown', finished_at=?, error=?
               WHERE execution_id=? AND status='delivering'""",
            (now, uncertain_error, str(execution_id)),
        )
        row = conn.execute(
            "SELECT status, error FROM deliveries WHERE execution_id=?",
            (str(execution_id),),
        ).fetchone()
        _prune_terminal_unlocked(conn)
    if row is None:
        return "timed out waiting for live gateway delivery"
    if row["status"] in {"delivered", "suppressed"}:
        return ""
    return str(row["error"] or f"delivery {row['status']}")


def enqueue_and_wait(
    execution_id: str,
    job: dict,
    content: str,
    *,
    for_failure: bool = False,
    timeout: Optional[float] = None,
) -> Optional[str]:
    """Queue delivery and wait for a gateway's terminal at-most-once outcome."""
    queued = enqueue(execution_id, job, content, for_failure=for_failure)
    if queued["status"] in _TERMINAL:
        return None if queued["status"] in {"delivered", "suppressed"} else str(
            queued.get("error") or f"delivery {queued['status']}"
        )
    wait_timeout = (
        DEFAULT_DELIVERY_WAIT_TIMEOUT_SECONDS if timeout is None else max(0.0, timeout)
    )
    def _terminal_row() -> Optional[dict]:
        row = get_status(execution_id)
        return row if row and row["status"] in _TERMINAL else None

    row = poll_until(_terminal_row, wait_timeout, 1.0)
    if row is None:
        return _terminalize_wait_timeout(execution_id) or None
    return None if row["status"] in {"delivered", "suppressed"} else str(
        row.get("error") or f"delivery {row['status']}"
    )