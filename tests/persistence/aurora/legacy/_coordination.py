"""Host-local ``CoordinationRepository`` (and ``SubagentLedger``) on ``aurora-coordination.db``.

Implements compression locks, turn leases, hygiene failure streaks, session handoffs, the async
delegation ledger, delivery obligations and resumable subagent records with zero ``sessions``
table and zero foreign keys to ``sessions``. Reuses ``DeliveryObligationVerbs`` and
``SubagentLedgerVerbs`` over ``LocalCoordination``.
"""
from __future__ import annotations

import json
import logging
import sqlite3
import time
from collections.abc import Sequence
from typing import TYPE_CHECKING, Any, Callable, Literal, Optional, TypeVar

from process_identity import holder_process_is_dead

from persistence.authority.coordination import COMPLETION_DELIVERIES, DELEGATION_CLAIM_STALE_SECONDS, DELEGATION_FAILURE_WINDOW_SECONDS, DELEGATION_MAX_DELIVERY_ATTEMPTS, DELEGATION_MAX_DURABLE_PENDING, DELEGATION_MAX_RETAINED_TERMINAL, DELEGATION_ORPHAN_STALE_SECONDS, DELEGATION_RETENTION_SECONDS, TURN_LEASE_SWEEP_GRACE_SECONDS, DelegationRecord, DelegationRecovery, DeliveryState, FinishedDelegationRow, HandoffState, HandoffStatus, InflightDelegation, OrphanCompletion, OwnerStamp, PendingCompletion, PendingHandoff, RecordedOwner
from persistence.authority.subagents import AUTO_RESUME_CANCELLED, AUTO_RESUME_MAX_ATTEMPTS, AutoResumeClaim, AutoStart, SubagentLimits, SubagentRecord, SubagentRecovery, SubagentState, SubagentWrite
from persistence.core.errors import AuthorityRefusal, HandoffUnsettled, PersistenceError, StoreReplaced
from persistence.core.identity import DelegationId, JsonValue, SessionId
from tests._fixtures.persistence_sqlite.authority.coordination import _claim_lease_row, _exhausted_warning, _replay_pending
from persistence.authority.coordination_rules import _json_object, _past_replay_age
from tests._fixtures.persistence_sqlite.authority.subagents import KEEP_WAITING_UNITS_SQL, OWED_SQL, SubagentLedgerVerbs, _at, _attempts, _refund as _subagent_refund, _row as _subagent_row, _unstarted_auto_claim, _upsert as _subagent_upsert, recover_subagents
from persistence.authority.metadata_keys import POLICY_PREFIX
from tests._fixtures.persistence_sqlite.gateway._delivery_ledger import LEDGER_PATIENCE_S, DeliveryObligationVerbs, _ensure_obligations_table
from persistence.aurora._base import Context, refuse
from tests.persistence.aurora.legacy._local import LocalCoordination, table_exists
from persistence.aurora._transport import quote

__all__ = [
    "AuroraCoordination",
    "ensure_compression_locks_table",
    "ensure_delegation_tables",
    "ensure_turn_leases_table",
]

if TYPE_CHECKING:
    from tests.persistence.aurora.legacy._worker_graph_coordination import WorkerGraphCoordination


_T = TypeVar("_T")

logger = logging.getLogger("hermes_state")
_LOCK_FAILURES = (PersistenceError, RuntimeError)


def ensure_compression_locks_table(conn: sqlite3.Connection) -> None:
    conn.execute(
        """CREATE TABLE IF NOT EXISTS compression_locks (
            session_id TEXT PRIMARY KEY,
            holder TEXT NOT NULL,
            acquired_at REAL NOT NULL,
            expires_at REAL NOT NULL
        )"""
    )


def ensure_turn_leases_table(conn: sqlite3.Connection) -> None:
    conn.execute(
        """CREATE TABLE IF NOT EXISTS session_turn_leases (
            conversation_id TEXT PRIMARY KEY,
            holder TEXT NOT NULL,
            acquired_at REAL NOT NULL,
            expires_at REAL NOT NULL
        )"""
    )


def _ensure_hygiene_table(conn: sqlite3.Connection) -> None:
    conn.execute(
        """CREATE TABLE IF NOT EXISTS gateway_hygiene_state (
            session_key TEXT PRIMARY KEY,
            failure_streak INTEGER NOT NULL DEFAULT 0
        )"""
    )


def _ensure_handoffs_table(conn: sqlite3.Connection) -> None:
    conn.execute(
        """CREATE TABLE IF NOT EXISTS session_handoffs (
            session_id TEXT PRIMARY KEY,
            handoff_state TEXT,
            handoff_platform TEXT,
            handoff_error TEXT,
            title TEXT,
            started_at REAL NOT NULL
        )"""
    )


def ensure_delegation_tables(conn: sqlite3.Connection) -> None:
    conn.execute(
        """CREATE TABLE IF NOT EXISTS async_delegations (
            delegation_id TEXT PRIMARY KEY,
            origin_session TEXT NOT NULL,
            origin_ui_session_id TEXT NOT NULL DEFAULT '',
            parent_session_id TEXT,
            state TEXT NOT NULL,
            dispatched_at REAL NOT NULL,
            completed_at REAL,
            updated_at REAL NOT NULL,
            event_json TEXT,
            result_json TEXT,
            delivery_state TEXT NOT NULL DEFAULT 'pending',
            delivery_attempts INTEGER NOT NULL DEFAULT 0,
            delivered_at REAL,
            owner_pid INTEGER,
            owner_started_at INTEGER,
            task_json TEXT,
            owner_execution_id TEXT,
            delivery_claim TEXT,
            delivery_claimed_at REAL,
            origin_session_id TEXT NOT NULL DEFAULT ''
        )"""
    )
    conn.execute(
        """CREATE TABLE IF NOT EXISTS resumable_subagents (
            subagent_id TEXT PRIMARY KEY,
            state TEXT NOT NULL,
            pinned INTEGER NOT NULL DEFAULT 0,
            stop_cause TEXT,
            owner_pid INTEGER,
            owner_started_at INTEGER,
            record_json TEXT NOT NULL,
            created_at REAL NOT NULL,
            updated_at REAL NOT NULL,
            expires_at REAL
        )"""
    )


def _resolve_turn_lease_key(conn: sqlite3.Connection, session_id: str) -> str:
    """Resolve the local conversation root for a turn lease without any ``sessions`` table."""
    if table_exists(conn, "binding_targets"):
        row = conn.execute(
            "SELECT owner_id FROM binding_targets WHERE session_id = ?", (session_id,),
        ).fetchone()
        if row is not None and row[0]:
            return str(row[0])
    if table_exists(conn, "state_meta"):
        for key, raw in conn.execute(
            "SELECT key, value FROM state_meta WHERE key GLOB ?", (POLICY_PREFIX + "*",),
        ).fetchall():
            try:
                receipt = json.loads(raw)
            except (ValueError, TypeError):
                continue
            if not isinstance(receipt, dict):
                continue
            owner = key[len(POLICY_PREFIX):]
            lineage = receipt.get("lineage")
            if owner == session_id or (isinstance(lineage, list) and session_id in lineage):
                return owner
    return session_id


def _check_settled(conn: sqlite3.Connection, session_id: str) -> None:
    now = time.time()
    candidates = sorted({session_id, _resolve_turn_lease_key(conn, session_id)})
    if table_exists(conn, "worker_executions"):
        for sid in candidates:
            rows = conn.execute(
                "SELECT status FROM worker_executions WHERE session_id = ? AND status != 'terminal'",
                (sid,),
            ).fetchall()
            statuses = {str(r[0]) for r in rows}
            if "unknown" in statuses:
                raise HandoffUnsettled("unknown_execution")
            if statuses:
                raise HandoffUnsettled("session_busy")
    if table_exists(conn, "session_turn_leases"):
        for sid in candidates:
            row = conn.execute(
                "SELECT holder, expires_at FROM session_turn_leases WHERE conversation_id = ?", (sid,),
            ).fetchone()
            if row is not None and float(row["expires_at"]) > now and not holder_process_is_dead(str(row["holder"])):
                raise HandoffUnsettled("session_busy")
    if table_exists(conn, "compression_locks"):
        for sid in candidates:
            row = conn.execute(
                "SELECT holder, expires_at FROM compression_locks WHERE session_id = ?", (sid,),
            ).fetchone()
            if row is not None and float(row["expires_at"]) >= now and not holder_process_is_dead(str(row["holder"])):
                raise HandoffUnsettled("session_busy")


class AuroraCoordination(DeliveryObligationVerbs, SubagentLedgerVerbs):
    """Host-local coordination repository over ``aurora-coordination.db``, with CP-synced turn leases when ``ctx`` is given."""

    def __init__(self, local: LocalCoordination, ctx: Optional[Context] = None) -> None:
        self._local = local
        self._store = local.store_adapter()
        self._ctx = ctx

    @classmethod
    def for_worker_graph(cls, local: WorkerGraphCoordination) -> AuroraCoordination:
        """Explicit graph-only seam: no persistent-store facade or session HTTP.

        Graph callbacks refuse unported domains, including obligations/hygiene.
        Default construction and backend assembly remain host-local.
        """
        instance = cls.__new__(cls)
        instance._local = local
        instance._store = None
        instance._ctx = None
        return instance

    # ── mixin hooks for DeliveryObligationVerbs & SubagentLedgerVerbs ───────

    def _ledger_setup(self, step: Callable[[sqlite3.Connection], None]) -> None:
        del step

    def _ledger_write(self, fn: Callable[[sqlite3.Connection], _T]) -> _T:
        return self._local.write(fn, setup=ensure_delegation_tables, patience_s=LEDGER_PATIENCE_S)

    def _ledger_read(self, read: Callable[[sqlite3.Connection], _T], *, default: Any = None) -> _T:
        return self._local.read(read, default=default, patience_s=LEDGER_PATIENCE_S)

    def _obligation_write(self, fn: Callable[[sqlite3.Connection], _T]) -> _T:
        return self._local.write(fn, setup=_ensure_obligations_table, patience_s=LEDGER_PATIENCE_S)

    def _obligation_read(self, read: Callable[[sqlite3.Connection], _T]) -> _T:
        return self._local.read(read, default=[], patience_s=LEDGER_PATIENCE_S)  # type: ignore[return-value]

    def _subagent_write(self, fn: Callable[[sqlite3.Connection], _T], gone: Any = None) -> _T:
        del gone
        return self._ledger_write(fn)

    def _subagent_read(self, read: Callable[[sqlite3.Connection], _T], gone: Any = None) -> _T:
        return self._local.read(read, default=gone, patience_s=LEDGER_PATIENCE_S)

    # ── SubagentLedgerVerbs overrides that avoid querying a local sessions table ─

    def list_pinned_subagents(self, *, max_resumable: int, now: Optional[float] = None) -> tuple[SubagentRecord, ...]:
        # The inherited implementation opens a physical store directly. Do not
        # graft a file/store facade onto the graph-only callback seam.
        if self._store is None:
            refuse("coordination.list_pinned_subagents")
        return super().list_pinned_subagents(max_resumable=max_resumable, now=now)

    def has_owed_subagents(self) -> bool:
        def _read(conn: sqlite3.Connection) -> bool:
            return (
                conn.execute(
                    f"SELECT 1 FROM resumable_subagents WHERE state IN ('resumable','expired') "
                    f"AND {OWED_SQL} LIMIT 1",
                ).fetchone()
                is not None
            )

        return self._local.read(_read, default=False)

    def subagent_parent_superseded(self, *, parent_session_id: SessionId) -> Optional[str]:
        del parent_session_id
        self._local.ensure_open()
        return None

    def claim_auto_resume(
        self,
        *,
        subagent_id: str,
        expected_attempts: int,
        parent_session_id: SessionId,
        owner_pid: int,
        owner_started_at: Optional[int],
        now: Optional[float] = None,
    ) -> AutoResumeClaim:
        at = _at(now)
        parent_sid = str(parent_session_id)

        def _do(conn: sqlite3.Connection) -> AutoResumeClaim:
            row = _subagent_row(conn, subagent_id)
            if (
                row is None
                or row.state != SubagentState.RESUMABLE
                or row.document.get("auto_off")
                or not row.document.get("auto_promised")
                or _attempts(row) != expected_attempts
                or expected_attempts >= AUTO_RESUME_MAX_ATTEMPTS
            ):
                return AutoResumeClaim(record=None, superseded=None)
            conn.execute(
                "UPDATE resumable_subagents SET state='claimed', owner_pid=?, owner_started_at=?, updated_at=?, "
                "record_json=json_set(record_json, '$.auto_attempts', ?, '$.auto_last_at', ?, '$.auto_claim', ?) "
                "WHERE subagent_id=? AND state='resumable'",
                (owner_pid, owner_started_at, at, expected_attempts + 1, at, parent_sid, subagent_id),
            )
            return AutoResumeClaim(record=_subagent_row(conn, subagent_id), superseded=None)

        return self._subagent_write(_do, AutoResumeClaim(record=None, superseded=None))

    def confirm_auto_start(self, *, subagent_id: str) -> Optional[str]:
        def _do(conn: sqlite3.Connection) -> Optional[str]:
            row = _subagent_row(conn, subagent_id)
            if row is None or not _unstarted_auto_claim(row):
                return AUTO_RESUME_CANCELLED
            return None

        return self._subagent_write(_do, AUTO_RESUME_CANCELLED)

    def start_auto_resumed_run(
        self,
        *,
        subagent_id: str,
        write: SubagentWrite,
        expected: SubagentRecord,
        owner_pid: int,
        now: Optional[float] = None,
    ) -> AutoStart:
        at = _at(now)

        def _do(conn: sqlite3.Connection) -> AutoStart:
            row = _subagent_row(conn, subagent_id)
            if row is not None and _unstarted_auto_claim(row) and row.owner_pid == owner_pid:
                if row != expected:
                    return AutoStart(written=False, cancelled=None)
                _subagent_upsert(conn, subagent_id, write, at)
                return AutoStart(written=True, cancelled=None)
            if row is not None and row.state in (SubagentState.STOPPED, SubagentState.SUPERSEDED):
                reason = row.document.get("auto_note") or "its parent stopped it"
                _subagent_refund(conn, subagent_id)
                return AutoStart(written=False, cancelled=f"{AUTO_RESUME_CANCELLED}: {reason}")
            return AutoStart(
                written=False,
                cancelled=f"{AUTO_RESUME_CANCELLED}: the record moved ({row.state.value if row else 'gone'})",
            )

        return self._subagent_write(_do, AutoStart(written=False, cancelled=None))

    # ── compression lock ────────────────────────────────────────────────────

    def try_acquire_compression_lock(self, *, session_id: SessionId, holder: str, ttl_seconds: float = 300.0) -> bool:
        if not session_id:
            return False
        now = time.time()
        expires_at = now + ttl_seconds

        def _do(conn: sqlite3.Connection) -> tuple[bool, Optional[str]]:
            return _claim_lease_row(
                conn,
                "compression_locks",
                "session_id",
                session_id,
                holder,
                now,
                expires_at,
                lambda h, e: e < now or holder_process_is_dead(h),
            )

        try:
            acquired, reclaimed_holder = self._local.write(_do, setup=ensure_compression_locks_table)
        except StoreReplaced:
            raise
        except _LOCK_FAILURES as exc:
            logger.warning("try_acquire_compression_lock(%s) failed: %s", session_id, exc)
            return False
        if reclaimed_holder:
            logger.warning(
                "Reclaimed stale compression lock for session=%s (holder=%s)",
                session_id,
                reclaimed_holder,
            )
        return bool(acquired)

    def refresh_compression_lock(self, *, session_id: SessionId, holder: str, ttl_seconds: float = 300.0) -> bool:
        if not session_id or not holder:
            return False
        expires_at = time.time() + ttl_seconds
        try:
            changed = self._local.write(
                lambda conn: conn.execute(
                    "UPDATE compression_locks SET expires_at = ? WHERE session_id = ? AND holder = ?",
                    (expires_at, session_id, holder),
                ).rowcount,
                setup=ensure_compression_locks_table,
            )
            return changed > 0
        except StoreReplaced:
            raise
        except _LOCK_FAILURES as exc:
            logger.warning("refresh_compression_lock(%s) failed: %s", session_id, exc)
            return False

    def release_compression_lock(self, *, session_id: SessionId, holder: str) -> None:
        if not session_id:
            return
        try:
            self._local.write(
                lambda conn: conn.execute(
                    "DELETE FROM compression_locks WHERE session_id = ? AND holder = ?",
                    (session_id, holder),
                ).rowcount,
                setup=ensure_compression_locks_table,
            )
        except StoreReplaced:
            raise
        except _LOCK_FAILURES as exc:
            logger.warning("release_compression_lock(%s) failed: %s", session_id, exc)

    def get_compression_lock_holder(self, *, session_id: SessionId) -> Optional[str]:
        if not session_id:
            return None

        def _read(conn: sqlite3.Connection) -> Optional[str]:
            row = conn.execute(
                "SELECT holder FROM compression_locks WHERE session_id = ? AND expires_at >= ?",
                (session_id, time.time()),
            ).fetchone()
            return None if row is None else str(row[0])

        return self._local.read(_read, default=None)

    # ── turn lease ──────────────────────────────────────────────────────────

    def _try_acquire_turn_lease_local(
        self, *, session_id: SessionId, holder: str, ttl_seconds: float, patience_s: Optional[float]
    ) -> bool:
        now = time.time()
        expires_at = now + max(0.1, float(ttl_seconds))

        def _do(conn: sqlite3.Connection) -> bool:
            conn.execute(
                "DELETE FROM session_turn_leases WHERE expires_at < ?",
                (now - TURN_LEASE_SWEEP_GRACE_SECONDS,),
            )
            conversation_id = _resolve_turn_lease_key(conn, session_id)
            return bool(
                _claim_lease_row(
                    conn,
                    "session_turn_leases",
                    "conversation_id",
                    conversation_id,
                    holder,
                    now,
                    expires_at,
                    lambda h, e: float(e) <= now or holder_process_is_dead(h),
                )[0]
            )

        return self._local.write(
            _do,
            setup=ensure_turn_leases_table,
            patience_s=30.0 if patience_s is None else float(patience_s),
        )

    def _refresh_turn_lease_local(
        self, *, session_id: SessionId, holder: str, ttl_seconds: float, patience_s: Optional[float]
    ) -> bool:
        expires_at = time.time() + max(0.1, float(ttl_seconds))

        def _do(conn: sqlite3.Connection) -> bool:
            conversation_id = _resolve_turn_lease_key(conn, session_id)
            return (
                conn.execute(
                    "UPDATE session_turn_leases SET expires_at = ? WHERE conversation_id = ? AND holder = ?",
                    (expires_at, conversation_id, holder),
                ).rowcount
                > 0
            )

        return self._local.write(
            _do,
            setup=ensure_turn_leases_table,
            patience_s=30.0 if patience_s is None else float(patience_s),
        )

    def _release_turn_lease_local(self, *, session_id: SessionId, holder: str) -> None:
        def _do(conn: sqlite3.Connection) -> None:
            conversation_id = _resolve_turn_lease_key(conn, session_id)
            conn.execute(
                "DELETE FROM session_turn_leases WHERE conversation_id = ? AND holder = ?",
                (conversation_id, holder),
            )

        self._local.write(_do, setup=ensure_turn_leases_table)

    def _turn_lease_expires_at_local(self, *, session_id: SessionId, holder: str) -> Optional[float]:
        def _read(conn: sqlite3.Connection) -> Optional[float]:
            conversation_id = _resolve_turn_lease_key(conn, session_id)
            row = conn.execute(
                "SELECT expires_at FROM session_turn_leases WHERE conversation_id = ? AND holder = ?",
                (conversation_id, holder),
            ).fetchone()
            return float(row[0]) if row is not None else None

        return self._local.read(_read, default=None)

    def try_acquire_turn_lease(
        self,
        *,
        session_id: SessionId,
        holder: str,
        ttl_seconds: float = 300.0,
        patience_s: Optional[float] = None,
    ) -> bool:
        if not session_id or not holder:
            return False
        ttl = max(0.1, float(ttl_seconds))
        if self._ctx is None:
            return self._try_acquire_turn_lease_local(
                session_id=session_id, holder=holder, ttl_seconds=ttl, patience_s=patience_s
            )
        self._ctx.require_writable()
        out = self._ctx.transport.request(
            "POST",
            f"/v1/sessions/{quote(session_id)}/turn-lease",
            body={"holder": holder, "ttl_seconds": ttl},
            entity="session",
            entity_id=str(session_id),
        )
        if out is not None:
            acquired = bool(out.get("acquired"))
            if acquired:
                self._ctx.turn_leases.clear_pending(str(session_id))
            return acquired
        # 404: session has not been created on CP yet; hold locally and sync once created.
        acquired = self._try_acquire_turn_lease_local(
            session_id=session_id, holder=holder, ttl_seconds=ttl, patience_s=patience_s
        )
        if acquired:
            self._ctx.turn_leases.mark_pending(str(session_id), holder, ttl)
        return acquired

    def refresh_turn_lease(
        self,
        *,
        session_id: SessionId,
        holder: str,
        ttl_seconds: float = 300.0,
        patience_s: Optional[float] = None,
    ) -> bool:
        if not session_id or not holder:
            return False
        ttl = max(0.1, float(ttl_seconds))
        if self._ctx is None:
            return self._refresh_turn_lease_local(
                session_id=session_id, holder=holder, ttl_seconds=ttl, patience_s=patience_s
            )
        self._ctx.require_writable()
        out = self._ctx.transport.request(
            "POST",
            f"/v1/sessions/{quote(session_id)}/turn-lease/refresh",
            body={"holder": holder, "ttl_seconds": ttl},
            entity="session",
            entity_id=str(session_id),
        )
        if out is not None and out.get("refreshed"):
            self._ctx.turn_leases.clear_pending(str(session_id), holder)
            return True
        if self._ctx.turn_leases.is_pending(str(session_id), holder):
            acq = self._ctx.transport.request(
                "POST",
                f"/v1/sessions/{quote(session_id)}/turn-lease",
                body={"holder": holder, "ttl_seconds": ttl},
                entity="session",
                entity_id=str(session_id),
            )
            if acq is not None:
                self._ctx.turn_leases.clear_pending(str(session_id), holder)
                return bool(acq.get("acquired"))
            refreshed = self._refresh_turn_lease_local(
                session_id=session_id, holder=holder, ttl_seconds=ttl, patience_s=patience_s
            )
            if refreshed:
                self._ctx.turn_leases.mark_pending(str(session_id), holder, ttl)
            return refreshed
        return False

    def release_turn_lease(self, *, session_id: SessionId, holder: str) -> None:
        if not session_id or not holder:
            return
        if self._ctx is None:
            self._release_turn_lease_local(session_id=session_id, holder=holder)
            return
        self._ctx.require_writable()
        was_pending = self._ctx.turn_leases.clear_pending(str(session_id), holder)
        self._ctx.transport.request(
            "DELETE",
            f"/v1/sessions/{quote(session_id)}/turn-lease",
            query={"holder": holder},
            entity="session",
            entity_id=str(session_id),
        )
        if was_pending or self._local.path.exists():
            self._release_turn_lease_local(session_id=session_id, holder=holder)

    def turn_lease_expires_at(self, *, session_id: SessionId, holder: str) -> Optional[float]:
        if not session_id or not holder:
            return None
        if self._ctx is None:
            return self._turn_lease_expires_at_local(session_id=session_id, holder=holder)
        out = self._ctx.transport.request(
            "GET",
            f"/v1/sessions/{quote(session_id)}/turn-lease",
            entity="session",
            entity_id=str(session_id),
        )
        if out is None:
            return self._turn_lease_expires_at_local(session_id=session_id, holder=holder)
        lease = out.get("lease")
        if isinstance(lease, dict) and lease.get("holder") == holder and lease.get("expires_at") is not None:
            return float(lease["expires_at"])
        if lease is None and self._ctx.turn_leases.is_pending(str(session_id), holder):
            return self._turn_lease_expires_at_local(session_id=session_id, holder=holder)
        return None

    # ── hygiene streak ──────────────────────────────────────────────────────

    def increment_hygiene_failure_streak(self, *, session_key: str) -> int:
        if not session_key:
            return 1

        def _do(conn: sqlite3.Connection) -> int:
            conn.execute(
                """INSERT INTO gateway_hygiene_state (session_key, failure_streak)
                   VALUES (?, 1)
                   ON CONFLICT(session_key) DO UPDATE SET
                       failure_streak = gateway_hygiene_state.failure_streak + 1""",
                (session_key,),
            )
            row = conn.execute(
                "SELECT failure_streak FROM gateway_hygiene_state WHERE session_key = ?",
                (session_key,),
            ).fetchone()
            return int(row[0])

        return self._local.write(_do, setup=_ensure_hygiene_table)

    def reset_hygiene_failure_streak(self, *, session_key: str) -> None:
        if not session_key:
            return
        self._local.write(
            lambda conn: conn.execute("DELETE FROM gateway_hygiene_state WHERE session_key = ?", (session_key,)),
            setup=_ensure_hygiene_table,
        )

    # ── handoffs (stored in session_handoffs, never a sessions table) ───────

    def request_handoff(self, *, session_id: SessionId, platform: str, require_settled: bool = False) -> bool:
        if not session_id:
            return False

        def _do(conn: sqlite3.Connection) -> bool:
            if require_settled:
                _check_settled(conn, session_id)
            row = conn.execute(
                "SELECT handoff_state FROM session_handoffs WHERE session_id = ?", (session_id,),
            ).fetchone()
            if row is not None and row["handoff_state"] not in (None, "completed", "failed"):
                return False
            conn.execute(
                """INSERT INTO session_handoffs (session_id, handoff_state, handoff_platform, handoff_error, started_at)
                   VALUES (?, 'pending', ?, NULL, ?)
                   ON CONFLICT(session_id) DO UPDATE SET
                       handoff_state = 'pending',
                       handoff_platform = excluded.handoff_platform,
                       handoff_error = NULL""",
                (session_id, platform, time.time()),
            )
            return True

        return self._local.write(_do, setup=_ensure_handoffs_table)

    def check_handoff_settled(self, *, session_id: SessionId) -> None:
        self._local.write(lambda conn: _check_settled(conn, session_id))

    def claim_handoff(self, *, session_id: SessionId) -> bool:
        return (
            self._local.write(
                lambda conn: conn.execute(
                    "UPDATE session_handoffs SET handoff_state = 'running' "
                    "WHERE session_id = ? AND handoff_state = 'pending'",
                    (session_id,),
                ).rowcount,
                setup=_ensure_handoffs_table,
            )
            > 0
        )

    def complete_handoff(self, *, session_id: SessionId) -> None:
        self._local.write(
            lambda conn: conn.execute(
                """INSERT INTO session_handoffs (session_id, handoff_state, handoff_error, started_at)
                   VALUES (?, 'completed', NULL, ?)
                   ON CONFLICT(session_id) DO UPDATE SET
                       handoff_state = 'completed',
                       handoff_error = NULL""",
                (session_id, time.time()),
            ).rowcount,
            setup=_ensure_handoffs_table,
        )

    def fail_handoff(
        self,
        *,
        session_id: SessionId,
        error: str,
        only_states: Optional[tuple[HandoffStatus, ...]] = None,
    ) -> bool:
        states = tuple(s.value if isinstance(s, HandoffStatus) else str(s) for s in (only_states or ()))
        sql = "UPDATE session_handoffs SET handoff_state = 'failed', handoff_error = ? WHERE session_id = ?"
        if states:
            sql += f" AND handoff_state IN ({', '.join('?' for _ in states)})"
        return (
            self._local.write(
                lambda conn: conn.execute(sql, (error[:500], session_id, *states)).rowcount,
                setup=_ensure_handoffs_table,
            )
            > 0
        )

    def reclaim_stale_running_handoffs(self, *, error: str) -> tuple[SessionId, ...]:
        def _do(conn: sqlite3.Connection) -> list[str]:
            rows = conn.execute("SELECT session_id FROM session_handoffs WHERE handoff_state = 'running'").fetchall()
            ids = [str(r[0]) for r in rows]
            if ids:
                conn.execute(
                    "UPDATE session_handoffs SET handoff_state = 'failed', handoff_error = ? "
                    "WHERE handoff_state = 'running'",
                    (error[:500],),
                )
            return ids

        try:
            ids = self._local.write(_do, setup=_ensure_handoffs_table) or []
        except Exception:
            logger.warning(
                "reclaim_stale_running_handoffs failed; stranded 'running' handoff rows (if any) were left in place",
                exc_info=True,
            )
            return ()
        return tuple(SessionId(sid) for sid in ids)

    def get_handoff(self, *, session_id: SessionId) -> Optional[HandoffState]:
        try:
            def _read(conn: sqlite3.Connection) -> Optional[HandoffState]:
                row = conn.execute(
                    "SELECT handoff_state, handoff_platform, handoff_error FROM session_handoffs WHERE session_id = ?",
                    (session_id,),
                ).fetchone()
                if row is None or row["handoff_state"] is None:
                    return None
                return HandoffState(
                    state=HandoffStatus(row["handoff_state"]),
                    platform=row["handoff_platform"],
                    error=row["handoff_error"],
                )

            return self._local.read(_read, default=None)
        except (PersistenceError, ValueError, TypeError, LookupError):
            return None

    def list_pending_handoffs(self) -> tuple[PendingHandoff, ...]:
        try:
            def _read(conn: sqlite3.Connection) -> tuple[PendingHandoff, ...]:
                rows = conn.execute(
                    "SELECT session_id, handoff_platform, title, started_at FROM session_handoffs "
                    "WHERE handoff_state = 'pending' ORDER BY started_at ASC",
                ).fetchall()
                return tuple(
                    PendingHandoff(
                        session_id=SessionId(str(r["session_id"])),
                        platform=r["handoff_platform"],
                        title=r["title"],
                        started_at=float(r["started_at"]),
                    )
                    for r in rows
                )

            return self._local.read(_read, default=())
        except (PersistenceError, ValueError, TypeError, LookupError):
            return ()

    def has_pending_handoffs(self) -> bool:
        return self._local.read(
            lambda conn: conn.execute(
                "SELECT 1 FROM session_handoffs WHERE handoff_state = 'pending' LIMIT 1",
            ).fetchone()
            is not None,
            default=False,
        )

    # ── delegation ledger ───────────────────────────────────────────────────

    def record_delegation_dispatch(
        self,
        *,
        delegation_id: DelegationId,
        origin_session: str,
        origin_ui_session_id: str,
        parent_session_id: Optional[SessionId],
        dispatched_at: float,
        owner: OwnerStamp,
        task: JsonValue,
        origin_session_id: str = "",
    ) -> None:
        now = time.time()

        def _do(conn: sqlite3.Connection) -> None:
            conn.execute(
                """INSERT OR REPLACE INTO async_delegations
                   (delegation_id, origin_session, origin_ui_session_id,
                    parent_session_id, state, dispatched_at, updated_at,
                    delivery_state, delivery_attempts, owner_pid,
                    owner_started_at, task_json, origin_session_id)
                   VALUES (?, ?, ?, ?, 'running', ?, ?, 'pending', 0, ?, ?, ?, ?)""",
                (
                    delegation_id, origin_session, origin_ui_session_id,
                    parent_session_id, dispatched_at, now, owner.pid, owner.started_at,
                    json.dumps(task), origin_session_id,
                ),
            )

        self._ledger_write(_do)

    def prune_delegation_ledger(self) -> None:
        cutoff = time.time() - DELEGATION_RETENTION_SECONDS
        keep = KEEP_WAITING_UNITS_SQL

        def _do(conn: sqlite3.Connection) -> None:
            conn.execute(
                "DELETE FROM async_delegations WHERE delivery_state='delivered' AND updated_at < ?" + keep,
                (cutoff,),
            )
            terminal_count = conn.execute(
                "SELECT COUNT(*) FROM async_delegations WHERE state!='running'" + keep,
            ).fetchone()[0]
            if terminal_count > DELEGATION_MAX_RETAINED_TERMINAL:
                conn.execute(
                    f"""DELETE FROM async_delegations WHERE delegation_id IN (
                        SELECT delegation_id FROM async_delegations
                        WHERE state!='running'{keep}
                        ORDER BY CASE delivery_state WHEN 'delivered' THEN 0 ELSE 1 END,
                                 updated_at ASC LIMIT ?
                    )""",
                    (terminal_count - DELEGATION_MAX_RETAINED_TERMINAL,),
                )
            pending_count = conn.execute(
                "SELECT COUNT(*) FROM async_delegations WHERE state!='running' AND delivery_state='pending'",
            ).fetchone()[0]
            if pending_count > DELEGATION_MAX_DURABLE_PENDING:
                conn.execute(
                    """DELETE FROM async_delegations WHERE delegation_id IN (
                        SELECT delegation_id FROM async_delegations
                        WHERE state!='running' AND delivery_state='pending'
                        ORDER BY updated_at ASC LIMIT ?
                    )""",
                    (pending_count - DELEGATION_MAX_DURABLE_PENDING,),
                )

        self._ledger_write(_do)

    def record_delegation_completion(
        self,
        *,
        delegation_id: DelegationId,
        state: str,
        completed_at: float,
        event: JsonValue,
        result: JsonValue,
        delivery: Literal["pending", "delivered"] = "pending",
    ) -> None:
        if delivery not in COMPLETION_DELIVERIES:
            raise AuthorityRefusal("invalid_params", field="delivery")
        now = time.time()

        def _do(conn: sqlite3.Connection) -> None:
            conn.execute(
                """UPDATE async_delegations SET state=?, completed_at=?, updated_at=?,
                   event_json=?, result_json=?, delivery_state=?
                   WHERE delegation_id=?""",
                (state, completed_at, now, json.dumps(event), json.dumps(result), delivery, delegation_id),
            )

        self._ledger_write(_do)

    def record_unit_child(self, *, delegation_id: DelegationId, entry: JsonValue) -> None:
        def _do(conn: sqlite3.Connection) -> None:
            row = conn.execute(
                "SELECT result_json FROM async_delegations WHERE delegation_id=? AND state='running'",
                (delegation_id,),
            ).fetchone()
            if row is None:
                return
            partial = json.loads(row[0] or "{}") or {}
            assert isinstance(entry, dict)
            results = [r for r in partial.get("results") or [] if r.get("task_index") != entry.get("task_index")]
            results.append(entry)
            conn.execute(
                "UPDATE async_delegations SET result_json=?, updated_at=? WHERE delegation_id=? AND state='running'",
                (json.dumps({"results": results, "partial": True}), time.time(), delegation_id),
            )

        self._ledger_write(_do)

    def recover_abandoned_delegations(
        self,
        *,
        recoveries: Sequence[DelegationRecovery],
        subagent_recoveries: Sequence[SubagentRecovery] = (),
        limits: Optional[SubagentLimits] = None,
    ) -> int:
        now = time.time()

        def _do(conn: sqlite3.Connection) -> int:
            recover_subagents(conn, subagent_recoveries, limits, now)
            recovered = 0
            for recovery in recoveries:
                cursor = conn.execute(
                    """UPDATE async_delegations SET state='unknown', completed_at=?,
                       updated_at=?, event_json=?, result_json=?, delivery_state=?
                       WHERE delegation_id=? AND state=? AND updated_at=?""",
                    (
                        recovery.completed_at, now, json.dumps(recovery.event), json.dumps(recovery.result),
                        recovery.delivery, recovery.delegation_id, recovery.expected_state,
                        recovery.expected_updated_at,
                    ),
                )
                recovered += cursor.rowcount
            return recovered

        return self._ledger_write(_do)

    def take_replayable_completions(self) -> tuple[PendingCompletion, ...]:
        now = time.time()

        def _do(conn: sqlite3.Connection) -> tuple[PendingCompletion, ...]:
            rows = conn.execute(
                """SELECT delegation_id, event_json, completed_at, dispatched_at
                   FROM async_delegations
                   WHERE state != 'running' AND delivery_state='pending' AND event_json IS NOT NULL
                   ORDER BY completed_at, delegation_id""",
            ).fetchall()
            return _replay_pending(conn, rows, now)

        return self._ledger_write(_do)

    def sweep_orphaned_completions(
        self,
        *,
        now: float,
        exclude_ids: frozenset[DelegationId] = frozenset(),
        dead_owners: frozenset[RecordedOwner],
        lost_ids: frozenset[DelegationId] = frozenset(),
    ) -> tuple[PendingCompletion, ...]:
        def _do(conn: sqlite3.Connection) -> tuple[PendingCompletion, ...]:
            rows = conn.execute(
                """SELECT delegation_id, event_json, completed_at, dispatched_at,
                          owner_pid, owner_started_at, delivery_attempts
                   FROM async_delegations
                   WHERE state!='running' AND delivery_state='pending'
                     AND event_json IS NOT NULL AND updated_at < ?
                     AND (delivery_claim IS NULL OR delivery_claimed_at < ?)
                   ORDER BY completed_at, delegation_id""",
                (now - DELEGATION_ORPHAN_STALE_SECONDS, now - DELEGATION_CLAIM_STALE_SECONDS),
            ).fetchall()
            orphans = []
            for delegation_id, payload, completed_at, dispatched_at, pid, started, attempts in rows:
                if delegation_id not in lost_ids and (
                    delegation_id in exclude_ids or RecordedOwner(pid=pid, started_at=started) not in dead_owners
                ):
                    continue
                if (attempts or 0) >= DELEGATION_MAX_DELIVERY_ATTEMPTS:
                    conn.execute(
                        """UPDATE async_delegations SET delivery_state='dropped',
                           delivery_claim=NULL, delivery_claimed_at=NULL, updated_at=?
                           WHERE delegation_id=? AND delivery_state='pending'""",
                        (now, delegation_id),
                    )
                    _exhausted_warning(delegation_id)
                    continue
                orphans.append((delegation_id, payload, completed_at, dispatched_at))
            return _replay_pending(conn, orphans, now)

        return self._ledger_write(_do)

    def _update_delivery(self, sql: str, params: tuple[Any, ...]) -> bool:
        return self._ledger_write(lambda conn: conn.execute(sql, params).rowcount == 1)

    def mark_delegation_delivered(self, *, delegation_id: DelegationId) -> bool:
        now = time.time()
        return self._update_delivery(
            """UPDATE async_delegations SET delivery_state='delivered', delivered_at=?, updated_at=?
               WHERE delegation_id=? AND delivery_state!='delivered'""",
            (now, now, delegation_id),
        )

    def claim_delivery(self, *, delegation_id: DelegationId, claim_id: str) -> bool:
        now = time.time()

        def _do(conn: sqlite3.Connection) -> bool:
            row = conn.execute(
                "SELECT delivery_state FROM async_delegations WHERE delegation_id=?",
                (delegation_id,),
            ).fetchone()
            if row is None:
                return True
            cur = conn.execute(
                """UPDATE async_delegations SET delivery_claim=?, delivery_claimed_at=?,
                   delivery_attempts=delivery_attempts+1, updated_at=?
                   WHERE delegation_id=? AND delivery_state='pending'
                     AND (delivery_claim IS NULL OR delivery_claimed_at < ?)""",
                (claim_id, now, now, delegation_id, now - DELEGATION_CLAIM_STALE_SECONDS),
            )
            return cur.rowcount == 1

        return self._ledger_write(_do)

    def release_delivery(self, *, delegation_id: DelegationId, claim_id: str) -> bool:
        now = time.time()

        def _do(conn: sqlite3.Connection) -> bool:
            capped = conn.execute(
                """UPDATE async_delegations SET delivery_state='dropped',
                   delivery_claim=NULL, delivery_claimed_at=NULL, updated_at=?
                   WHERE delegation_id=? AND delivery_state='pending'
                     AND delivery_claim=? AND delivery_attempts>=?""",
                (now, delegation_id, claim_id, DELEGATION_MAX_DELIVERY_ATTEMPTS),
            )
            if capped.rowcount == 1:
                _exhausted_warning(delegation_id)
                return True
            cur = conn.execute(
                """UPDATE async_delegations SET delivery_claim=NULL,
                   delivery_claimed_at=NULL, updated_at=?
                   WHERE delegation_id=? AND delivery_state='pending'
                     AND delivery_claim=?""",
                (now, delegation_id, claim_id),
            )
            return cur.rowcount == 1

        return self._ledger_write(_do)

    def defer_delivery(self, *, delegation_id: DelegationId, claim_id: str) -> bool:
        return self._update_delivery(
            """UPDATE async_delegations SET delivery_claim=NULL,
               delivery_claimed_at=NULL, delivery_attempts=MAX(0, delivery_attempts-1),
               updated_at=?
               WHERE delegation_id=? AND delivery_state='pending' AND delivery_claim=?""",
            (time.time(), delegation_id, claim_id),
        )

    def drop_delivery(self, *, delegation_id: DelegationId, claim_id: str) -> bool:
        return self._update_delivery(
            """UPDATE async_delegations SET delivery_state='dropped',
               updated_at=?, delivery_claim=NULL, delivery_claimed_at=NULL
               WHERE delegation_id=? AND delivery_state='pending' AND delivery_claim=?""",
            (time.time(), delegation_id, claim_id),
        )

    def complete_delivery(self, *, delegation_id: DelegationId, claim_id: str) -> bool:
        now = time.time()
        return self._update_delivery(
            """UPDATE async_delegations SET delivery_state='delivered',
               delivered_at=?, updated_at=?, delivery_claim=NULL, delivery_claimed_at=NULL
               WHERE delegation_id=? AND delivery_state='pending' AND delivery_claim=?""",
            (now, now, delegation_id, claim_id),
        )

    def reopen_admitted_completion(self, *, delegation_id: DelegationId) -> Optional[PendingCompletion]:
        now = time.time()

        def _do(conn: sqlite3.Connection) -> Optional[PendingCompletion]:
            exhausted = conn.execute(
                """UPDATE async_delegations SET delivery_state='dropped', updated_at=?
                   WHERE delegation_id=? AND delivery_state='delivered' AND delivery_attempts>=?""",
                (now, delegation_id, DELEGATION_MAX_DELIVERY_ATTEMPTS),
            )
            if exhausted.rowcount == 1:
                _exhausted_warning(delegation_id)
                return None
            reopened = conn.execute(
                """UPDATE async_delegations SET delivery_state='pending',
                   delivered_at=NULL, updated_at=?
                   WHERE delegation_id=? AND delivery_state='delivered' AND event_json IS NOT NULL""",
                (now, delegation_id),
            )
            if reopened.rowcount != 1:
                return None
            rows = conn.execute(
                "SELECT delegation_id, event_json, completed_at, dispatched_at "
                "FROM async_delegations WHERE delegation_id=?",
                (delegation_id,),
            ).fetchall()
            offered = _replay_pending(conn, rows, now)
            return offered[0] if offered else None

        return self._ledger_write(_do)

    def delete_unscheduled_delegation(self, *, delegation_id: DelegationId) -> None:
        self._ledger_write(
            lambda conn: conn.execute("DELETE FROM async_delegations WHERE delegation_id=?", (delegation_id,)).rowcount,
        )

    def get_delegation(self, *, delegation_id: DelegationId) -> Optional[DelegationRecord]:
        def _read(conn: sqlite3.Connection) -> Optional[DelegationRecord]:
            row = conn.execute(
                """SELECT origin_session, state, dispatched_at, completed_at,
                          result_json, delivery_state, delivery_attempts, origin_session_id
                   FROM async_delegations WHERE delegation_id=?""",
                (delegation_id,),
            ).fetchone()
            if row is None:
                return None
            return DelegationRecord(
                delegation_id=delegation_id,
                origin_session=row[0],
                state=row[1],
                dispatched_at=row[2],
                completed_at=row[3],
                result=json.loads(row[4]) if row[4] else None,
                delivery_state=DeliveryState(row[5]),
                delivery_attempts=row[6],
                origin_session_id=row[7] or "",
            )

        return self._ledger_read(_read, default=None)

    def list_finished_delegations(
        self,
        *,
        origin_ui_session_id: str = "",
        parent_session_id: str = "",
        limit: int = 20,
        now: Optional[float] = None,
    ) -> tuple[FinishedDelegationRow, ...]:
        selectors = [
            (col, val)
            for col, val in (("origin_ui_session_id", origin_ui_session_id), ("parent_session_id", parent_session_id))
            if val
        ]
        if not selectors:
            return ()
        cutoff = (now if now is not None else time.time()) - DELEGATION_FAILURE_WINDOW_SECONDS
        owner_sql = " OR ".join(f"{col}=?" for col, _ in selectors)

        def _read(conn: sqlite3.Connection) -> tuple[FinishedDelegationRow, ...]:
            rows = conn.execute(
                f"""SELECT delegation_id, state, dispatched_at, completed_at, task_json, result_json
                    FROM async_delegations
                    WHERE ({owner_sql}) AND state!='running' AND completed_at >= ?
                    ORDER BY completed_at DESC LIMIT ?""",
                (*(val for _, val in selectors), cutoff, limit),
            ).fetchall()
            return tuple(
                FinishedDelegationRow(
                    delegation_id=DelegationId(delegation_id),
                    state=state,
                    dispatched_at=dispatched_at,
                    completed_at=completed_at,
                    task=_json_object(task_json),
                    result=_json_object(result_json),
                )
                for delegation_id, state, dispatched_at, completed_at, task_json, result_json in rows
            )

        return self._ledger_read(_read, default=())

    def list_inflight_delegations(self) -> tuple[InflightDelegation, ...]:
        def _read(conn: sqlite3.Connection) -> tuple[InflightDelegation, ...]:
            rows = conn.execute(
                """SELECT delegation_id, origin_session, origin_ui_session_id,
                          parent_session_id, dispatched_at, owner_pid,
                          owner_started_at, task_json, origin_session_id, result_json, state, updated_at
                   FROM async_delegations WHERE state='running'""",
            ).fetchall()
            return tuple(
                InflightDelegation(
                    delegation_id=DelegationId(delegation_id),
                    origin_session=session_key,
                    origin_ui_session_id=origin_ui,
                    parent_session_id=parent_id,
                    dispatched_at=dispatched_at,
                    owner_pid=pid,
                    owner_started_at=started,
                    task=json.loads(task_json or "{}"),
                    origin_session_id=origin_sid or "",
                    result=json.loads(result_json) if result_json else None,
                    state=last_state,
                    updated_at=updated_at,
                )
                for (
                    delegation_id, session_key, origin_ui, parent_id, dispatched_at, pid, started,
                    task_json, origin_sid, result_json, last_state, updated_at,
                ) in rows
            )

        return self._ledger_read(_read, default=())

    def has_replayable_completions(self) -> bool:
        return self._ledger_read(
            lambda conn: conn.execute(
                "SELECT 1 FROM async_delegations WHERE state != 'running' "
                "AND delivery_state='pending' AND event_json IS NOT NULL LIMIT 1",
            ).fetchone()
            is not None,
            default=False,
        )

    def list_orphan_completion_owners(self, *, now: float) -> frozenset[RecordedOwner]:
        def _read(conn: sqlite3.Connection) -> frozenset[RecordedOwner]:
            rows = conn.execute(
                """SELECT DISTINCT owner_pid, owner_started_at
                   FROM async_delegations
                   WHERE state!='running' AND delivery_state='pending'
                     AND event_json IS NOT NULL AND updated_at < ?
                     AND (delivery_claim IS NULL OR delivery_claimed_at < ?)""",
                (now - DELEGATION_ORPHAN_STALE_SECONDS, now - DELEGATION_CLAIM_STALE_SECONDS),
            ).fetchall()
            return frozenset(RecordedOwner(pid=pid, started_at=started) for pid, started in rows)

        return self._ledger_read(_read, default=frozenset())

    def list_orphan_completions(self, *, now: float) -> tuple[OrphanCompletion, ...]:
        def _read(conn: sqlite3.Connection) -> tuple[OrphanCompletion, ...]:
            rows = conn.execute(
                """SELECT delegation_id, owner_pid, owner_started_at, updated_at
                   FROM async_delegations
                   WHERE state!='running' AND delivery_state='pending'
                     AND event_json IS NOT NULL AND updated_at < ?
                     AND (delivery_claim IS NULL OR delivery_claimed_at < ?)
                   ORDER BY completed_at, delegation_id""",
                (now - DELEGATION_ORPHAN_STALE_SECONDS, now - DELEGATION_CLAIM_STALE_SECONDS),
            ).fetchall()
            return tuple(
                OrphanCompletion(
                    delegation_id=DelegationId(delegation_id),
                    owner=RecordedOwner(pid=pid, started_at=started),
                    updated_at=updated_at,
                )
                for delegation_id, pid, started, updated_at in rows
            )

        return self._ledger_read(_read, default=())

    def list_orphan_completion_offers(
        self,
        *,
        now: float,
        exclude_ids: frozenset[DelegationId] = frozenset(),
        dead_owners: frozenset[RecordedOwner],
        lost_ids: frozenset[DelegationId] = frozenset(),
    ) -> tuple[PendingCompletion, ...]:
        def _read(conn: sqlite3.Connection) -> tuple[PendingCompletion, ...]:
            rows = conn.execute(
                """SELECT delegation_id, event_json, completed_at, dispatched_at,
                          owner_pid, owner_started_at, delivery_attempts
                   FROM async_delegations
                   WHERE state!='running' AND delivery_state='pending'
                     AND event_json IS NOT NULL AND updated_at < ?
                     AND (delivery_claim IS NULL OR delivery_claimed_at < ?)
                   ORDER BY completed_at, delegation_id""",
                (now - DELEGATION_ORPHAN_STALE_SECONDS, now - DELEGATION_CLAIM_STALE_SECONDS),
            ).fetchall()
            return tuple(
                PendingCompletion(
                    delegation_id=DelegationId(delegation_id),
                    event=json.loads(payload),
                    completed_at=completed_at,
                    dispatched_at=dispatched_at,
                )
                for delegation_id, payload, completed_at, dispatched_at, pid, started, attempts in rows
                if (
                    delegation_id in lost_ids
                    or (
                        delegation_id not in exclude_ids
                        and RecordedOwner(pid=pid, started_at=started) in dead_owners
                    )
                )
                and (attempts or 0) < DELEGATION_MAX_DELIVERY_ATTEMPTS
                and not _past_replay_age(now, completed_at, dispatched_at)
            )

        return self._ledger_read(_read, default=())

    def get_admitted_completion(self, *, delegation_id: DelegationId) -> Optional[PendingCompletion]:
        def _read(conn: sqlite3.Connection) -> Optional[PendingCompletion]:
            row = conn.execute(
                """SELECT event_json, completed_at, dispatched_at, delivery_attempts
                   FROM async_delegations
                   WHERE delegation_id=? AND delivery_state='delivered' AND event_json IS NOT NULL""",
                (delegation_id,),
            ).fetchone()
            if (
                row is None
                or row[3] >= DELEGATION_MAX_DELIVERY_ATTEMPTS
                or _past_replay_age(time.time(), row[1], row[2])
            ):
                return None
            return PendingCompletion(
                delegation_id=delegation_id,
                event=json.loads(row[0]),
                completed_at=row[1],
                dispatched_at=row[2],
            )

        return self._ledger_read(_read, default=None)
