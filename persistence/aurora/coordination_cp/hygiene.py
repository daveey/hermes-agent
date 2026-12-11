"""SQL-free compression, precreation turn leases, hygiene and handoffs.

Host liveness is observed on a detached cut for each proven-CAS attempt. No
liveness probe is evaluated in a reducer; CP failures propagate, never fall back.
Remote session leases retain the existing session API and pending sync contract.
"""
from __future__ import annotations

import json
import time
from typing import Any

from process_identity import holder_process_is_dead

from ...authority.coordination import TURN_LEASE_SWEEP_GRACE_SECONDS, HandoffState, HandoffStatus, PendingHandoff
from ...core.errors import HandoffUnsettled
from ...core.identity import SessionId
from persistence.authority.metadata_keys import POLICY_PREFIX
from .._base import Context
from .._transport import quote
from .binding_rows import raw_rows, target
from .profile_graph import ProfileSnapshot, ProfileTransaction

__all__ = ['CPHygiene']


def turn_key(state: ProfileSnapshot, session_id: str) -> str:
    row = target(state, session_id)
    if row is not None and row['owner_id']:
        return row['owner_id']
    for row in sorted(raw_rows(state), key=lambda r: r['key']):
        if not row['key'].startswith(POLICY_PREFIX):
            continue
        try:
            receipt = json.loads(row['value'])
        except (ValueError, TypeError):
            continue
        if not isinstance(receipt, dict):
            continue
        owner, lineage = row['key'][len(POLICY_PREFIX):], receipt.get('lineage')
        if owner == session_id or isinstance(lineage, list) and session_id in lineage:
            return owner
    return session_id


def _lease(state: ProfileSnapshot, table: str, key: str, value: str) -> dict[str, Any] | None:
    return next((r for r in state.workers[table] if r[key] == value), None)


def _typed_legacy_session_key(ctx: Context, sid: str) -> str | None:
    from persistence.conversation.continuation import _is_explicit_fork_child_row
    from ...core.errors import AuthorityRefusal
    from .typed_legacy_runtime import observe

    try:
        observed = observe(ctx, sid)
    except AuthorityRefusal as exc:
        if exc.reason == 'storage_unavailable':
            return None
        raise
    if observed is None:
        return None
    current = observed.record
    seen = {sid}
    while current is not None:
        parent_id = current.parent_session_id
        row = {
            'source': current.source,
            'model_config': current.model_config,
            'parent_session_id': parent_id,
        }
        if not parent_id or str(parent_id) in seen or _is_explicit_fork_child_row(None, row, include_reset=True):
            break
        try:
            parent_obs = observe(ctx, str(parent_id))
        except AuthorityRefusal as exc:
            if exc.reason == 'storage_unavailable':
                break
            raise
        if parent_obs is None or parent_obs.record.end_reason != 'compression':
            break
        seen.add(str(parent_id))
        current = parent_obs.record
    return str(current.session_id)


def _physical_session_key(ctx: Context | None, sid: str) -> str | None:
    if ctx is None:
        return None
    from persistence.conversation.continuation import _is_explicit_fork_child_row
    from .session_records import SessionRecords

    legacy_key = _typed_legacy_session_key(ctx, str(sid))
    if legacy_key is not None:
        return legacy_key

    sessions = SessionRecords(ctx, str(sid)).rows
    current = sessions.get(str(sid))
    if current is None:
        return None
    seen = {str(sid)}
    while current:
        parent_id = current['parent_session_id']
        if not parent_id or parent_id in seen or _is_explicit_fork_child_row(None, current, include_reset=True):
            break
        parent = sessions.get(parent_id)
        if parent is None or parent['end_reason'] != 'compression':
            break
        seen.add(parent_id)
        current = parent
    return current['id']


def _settled(state: ProfileSnapshot, sid: str, now: float, dead: frozenset[str],
             extra_key: str | None = None) -> None:
    candidates = sorted({sid, turn_key(state, sid), *(() if extra_key is None else (extra_key,))})
    for candidate in candidates:
        statuses = {r['status'] for r in state.workers['executions'] if r['session_id'] == candidate and r['status'] != 'terminal'}
        if 'unknown' in statuses:
            raise HandoffUnsettled('unknown_execution')
        if statuses:
            raise HandoffUnsettled('session_busy')
    for table, key in (('turn_leases', 'conversation_id'), ('compression_locks', 'session_id')):
        for candidate in candidates:
            row = _lease(state, table, key, candidate)
            if row is None:
                continue
            live = row['expires_at'] > now if table == 'turn_leases' else row['expires_at'] >= now
            if live and row['holder'] not in dead:
                raise HandoffUnsettled('session_busy')


class CPHygiene:
    def __init__(
        self,
        transaction: ProfileTransaction,
        ctx: Context | None = None,
        *,
        remote_ctx: Context | None = None,
    ) -> None:
        if remote_ctx is not None and remote_ctx.coordination_owner is not None:
            raise ValueError('remote_ctx must not carry a physical coordination_owner')
        self._transaction, self._ctx = transaction, ctx
        self._explicit_remote_ctx = remote_ctx

    @property
    def _remote_ctx(self) -> Context | None:
        if self._explicit_remote_ctx is not None:
            return self._explicit_remote_ctx
        # Physical-owner stores wrap ctx.transport in PhysicalTransport, which
        # rejects unowned /v1/sessions/*/turn-lease calls; keep turn leases on
        # the owner-fenced ProfileTransaction (enforced by transcript_edit).
        return None if self._ctx is None or self._ctx.coordination_owner is not None else self._ctx

    def _resolved_turn_key(self, sid: str, *, write: bool) -> str | None:
        if self._remote_ctx is not None:
            return None
        ctx = self._ctx
        if ctx is None or ctx.coordination_owner is None:
            return None
        if write:
            self._transaction.ensure_open(write=True)
            ctx.require_writable()
        else:
            self._transaction.ensure_open()
        return _physical_session_key(ctx, str(sid))

    def _observed(self, build, *, write: bool):
        def prepare(state):
            holders = {r['holder'] for table in ('turn_leases', 'compression_locks') for r in state.workers[table]}
            dead = frozenset(holder for holder in holders if holder_process_is_dead(holder))
            return build(dead)
        return self._transaction.run_prepared(prepare, write=write)

    def _acquire(self, sid: str, holder: str, ttl: float, *, compression: bool) -> bool:
        resolved = None if compression else self._resolved_turn_key(sid, write=True)
        now = time.time()
        table, key = ('compression_locks', 'session_id') if compression else ('turn_leases', 'conversation_id')
        def build(dead):
            def reduce(state):
                rows = state.workers[table]
                if not compression:
                    rows[:] = [r for r in rows if r['expires_at'] >= now-TURN_LEASE_SWEEP_GRACE_SECONDS]
                value = sid if compression else (resolved or turn_key(state, sid))
                old = _lease(state, table, key, value)
                expired = old is not None and (old['expires_at'] < now if compression else old['expires_at'] <= now)
                if old is not None and (expired or old['holder'] in dead):
                    rows.remove(old)
                    old = None
                if old is None:
                    rows.append({key: value, 'holder': holder, 'acquired_at': now, 'expires_at': now+ttl})
                    return True
                # INSERT OR IGNORE does not renew the same holder's expiry.
                return old['holder'] == holder
            return reduce
        return self._observed(build, write=True)

    def try_acquire_compression_lock(self, *, session_id: SessionId, holder: str, ttl_seconds: float = 300.0) -> bool:
        if not session_id:
            return False
        return self._acquire(session_id, holder, ttl_seconds, compression=True)

    def _refresh(self, sid: str, holder: str, ttl: float, *, compression: bool) -> bool:
        resolved = None if compression else self._resolved_turn_key(sid, write=True)
        expires = time.time()+ttl
        def reduce(state):
            table, key = ('compression_locks', 'session_id') if compression else ('turn_leases', 'conversation_id')
            value = sid if compression else (resolved or turn_key(state, sid))
            row = _lease(state, table, key, value)
            if row is None or row['holder'] != holder:
                return False
            row['expires_at'] = expires
            return True
        return self._transaction.run(reduce, write=True)

    def refresh_compression_lock(self, *, session_id: SessionId, holder: str, ttl_seconds: float = 300.0) -> bool:
        if not session_id or not holder:
            return False
        return self._refresh(session_id, holder, ttl_seconds, compression=True)

    def _release(self, sid: str, holder: str, *, compression: bool) -> None:
        resolved = None if compression else self._resolved_turn_key(sid, write=True)
        def reduce(state):
            table, key = ('compression_locks', 'session_id') if compression else ('turn_leases', 'conversation_id')
            value = sid if compression else (resolved or turn_key(state, sid))
            state.workers[table] = [r for r in state.workers[table] if (r[key], r['holder']) != (value, holder)]
        self._transaction.run(reduce, write=True)

    def release_compression_lock(self, *, session_id: SessionId, holder: str) -> None:
        if session_id:
            self._release(session_id, holder, compression=True)

    def get_compression_lock_holder(self, *, session_id: SessionId) -> str | None:
        if not session_id:
            return None
        now = time.time()
        def read(state):
            row = _lease(state, 'compression_locks', 'session_id', session_id)
            return row['holder'] if row is not None and row['expires_at'] >= now else None
        return self._transaction.run(read, write=False)

    def _session_lease(self, method: str, sid: str, *, suffix: str = '', **kwargs):
        ctx = self._remote_ctx
        if ctx is None:
            raise ValueError('session lease transport requires a context')
        if method != 'GET':
            self._transaction.ensure_open(write=True)
            ctx.require_writable()
        else:
            self._transaction.ensure_open()
        return ctx.transport.request(method, f'/v1/sessions/{quote(sid)}/turn-lease'+suffix,
                                           entity='session', entity_id=str(sid), **kwargs)

    def try_acquire_turn_lease(self, *, session_id: SessionId, holder: str, ttl_seconds: float = 300.0,
                               patience_s: float | None = None) -> bool:
        del patience_s
        if not session_id or not holder:
            return False
        ttl = max(0.1, float(ttl_seconds))
        rctx = self._remote_ctx
        if rctx is not None:
            out = self._session_lease('POST', session_id, body=dict(holder=holder, ttl_seconds=ttl))
            if out is not None:
                acquired = bool(out.get('acquired'))
                if acquired:
                    rctx.turn_leases.clear_pending(str(session_id))
                return acquired
        acquired = self._acquire(session_id, holder, ttl, compression=False)
        if acquired and rctx is not None:
            rctx.turn_leases.mark_pending(str(session_id), holder, ttl)
        return acquired

    def refresh_turn_lease(self, *, session_id: SessionId, holder: str, ttl_seconds: float = 300.0,
                           patience_s: float | None = None) -> bool:
        del patience_s
        if not session_id or not holder:
            return False
        ttl = max(0.1, float(ttl_seconds))
        rctx = self._remote_ctx
        if rctx is None:
            return self._refresh(session_id, holder, ttl, compression=False)
        out = self._session_lease('POST', session_id, suffix='/refresh', body=dict(holder=holder, ttl_seconds=ttl))
        if out is not None and out.get('refreshed'):
            rctx.turn_leases.clear_pending(str(session_id), holder)
            return True
        if not rctx.turn_leases.is_pending(str(session_id), holder):
            return False
        acquired = self._session_lease('POST', session_id, body=dict(holder=holder, ttl_seconds=ttl))
        if acquired is not None:
            rctx.turn_leases.clear_pending(str(session_id), holder)
            return bool(acquired.get('acquired'))
        refreshed = self._refresh(session_id, holder, ttl, compression=False)
        if refreshed:
            rctx.turn_leases.mark_pending(str(session_id), holder, ttl)
        return refreshed

    def release_turn_lease(self, *, session_id: SessionId, holder: str) -> None:
        if not session_id or not holder:
            return
        rctx = self._remote_ctx
        if rctx is not None:
            self._transaction.ensure_open(write=True)
            rctx.require_writable()
            rctx.turn_leases.clear_pending(str(session_id), holder)
            self._session_lease('DELETE', session_id, query={'holder': holder})
        # CP owner cut replaces the old cleanup of the physical local lease.
        self._release(session_id, holder, compression=False)

    def turn_lease_expires_at(self, *, session_id: SessionId, holder: str) -> float | None:
        if not session_id or not holder:
            return None
        rctx = self._remote_ctx
        if rctx is not None:
            out = self._session_lease('GET', session_id)
            if out is not None:
                lease = out.get('lease')
                if isinstance(lease, dict) and lease.get('holder') == holder and lease.get('expires_at') is not None:
                    return float(lease['expires_at'])
                if lease is not None or not rctx.turn_leases.is_pending(str(session_id), holder):
                    return None
        resolved = self._resolved_turn_key(session_id, write=False)
        def read(state):
            row = _lease(state, 'turn_leases', 'conversation_id', resolved or turn_key(state, session_id))
            return float(row['expires_at']) if row is not None and row['holder'] == holder else None
        return self._transaction.run(read, write=False)

    def increment_hygiene_failure_streak(self, *, session_key: str) -> int:
        if not session_key:
            return 1
        def reduce(state):
            rows = state.hygiene['entries']
            row = next((r for r in rows if r['session_key'] == session_key), None)
            if row is None:
                row = dict(session_key=session_key, failure_streak=0)
                rows.append(row)
            row['failure_streak'] += 1
            return row['failure_streak']
        return self._transaction.run(reduce, write=True)

    def reset_hygiene_failure_streak(self, *, session_key: str) -> None:
        if not session_key:
            return
        def reduce(state):
            state.hygiene['entries'] = [r for r in state.hygiene['entries'] if r['session_key'] != session_key]
        self._transaction.run(reduce, write=True)

    def _assert_remote_turn_lease_settled(self, sid: str, now: float) -> None:
        rctx = self._remote_ctx
        if rctx is None:
            return
        self._transaction.ensure_open(write=True)
        rctx.require_writable()
        out = self._session_lease('GET', sid)
        if not isinstance(out, dict):
            return
        lease = out.get('lease')
        if not isinstance(lease, dict):
            return
        holder = lease.get('holder')
        expires_at = lease.get('expires_at')
        if (
            isinstance(holder, str)
            and holder
            and isinstance(expires_at, (int, float))
            and float(expires_at) > now
            and not holder_process_is_dead(holder)
        ):
            raise HandoffUnsettled('session_busy')

    def request_handoff(self, *, session_id: SessionId, platform: str, require_settled: bool = False) -> bool:
        if not session_id:
            return False
        resolved = self._resolved_turn_key(session_id, write=True) if require_settled else None
        now = time.time()
        if require_settled:
            self._assert_remote_turn_lease_settled(str(session_id), now)
        def build(dead):
            def reduce(state):
                if require_settled:
                    _settled(state, session_id, now, dead, extra_key=resolved)
                row = _lease(state, 'handoffs', 'session_id', session_id)
                if row is not None and row['handoff_state'] not in (None, 'completed', 'failed'):
                    return False
                if row is None:
                    row = dict(session_id=session_id, handoff_state=None, handoff_platform=None,
                               handoff_error=None, title=None, started_at=now)
                    state.workers['handoffs'].append(row)
                row.update(handoff_state='pending', handoff_platform=platform, handoff_error=None)
                return True
            return reduce
        if require_settled:
            return self._observed(build, write=True)
        return self._transaction.run(build(frozenset()), write=True)

    def check_handoff_settled(self, *, session_id: SessionId) -> None:
        resolved = self._resolved_turn_key(session_id, write=True)
        now = time.time()
        self._assert_remote_turn_lease_settled(str(session_id), now)
        self._observed(lambda dead: lambda s: _settled(s, session_id, now, dead, extra_key=resolved), write=True)

    def claim_handoff(self, *, session_id: SessionId) -> bool:
        def reduce(state):
            row = _lease(state, 'handoffs', 'session_id', session_id)
            if row is None or row['handoff_state'] != 'pending':
                return False
            row['handoff_state'] = 'running'
            return True
        return self._transaction.run(reduce, write=True)

    def complete_handoff(self, *, session_id: SessionId) -> None:
        now = time.time()
        def reduce(state):
            row = _lease(state, 'handoffs', 'session_id', session_id)
            if row is None:
                row = dict(session_id=session_id, handoff_state=None, handoff_platform=None,
                           handoff_error=None, title=None, started_at=now)
                state.workers['handoffs'].append(row)
            row.update(handoff_state='completed', handoff_error=None)
        self._transaction.run(reduce, write=True)

    def fail_handoff(self, *, session_id: SessionId, error: str,
                     only_states: tuple[HandoffStatus, ...] | None = None) -> bool:
        states = tuple(s.value if isinstance(s, HandoffStatus) else str(s) for s in (only_states or ()))
        def reduce(state):
            row = _lease(state, 'handoffs', 'session_id', session_id)
            if row is None or states and row['handoff_state'] not in states:
                return False
            row.update(handoff_state='failed', handoff_error=error[:500])
            return True
        return self._transaction.run(reduce, write=True)

    def reclaim_stale_running_handoffs(self, *, error: str) -> tuple[SessionId, ...]:
        def reduce(state):
            ids = []
            for row in state.workers['handoffs']:
                if row['handoff_state'] == 'running':
                    ids.append(SessionId(row['session_id']))
                    row.update(handoff_state='failed', handoff_error=error[:500])
            return tuple(ids)
        return self._transaction.run(reduce, write=True)

    def get_handoff(self, *, session_id: SessionId) -> HandoffState | None:
        def read(state):
            row = _lease(state, 'handoffs', 'session_id', session_id)
            if row is None or row['handoff_state'] is None:
                return None
            try:
                status = HandoffStatus(row['handoff_state'])
            except ValueError:
                return None
            return HandoffState(state=status, platform=row['handoff_platform'], error=row['handoff_error'])
        return self._transaction.run(read, write=False)

    def list_pending_handoffs(self) -> tuple[PendingHandoff, ...]:
        def read(state):
            rows = sorted((r for r in state.workers['handoffs'] if r['handoff_state'] == 'pending'), key=lambda r: r['started_at'])
            return tuple(PendingHandoff(session_id=SessionId(r['session_id']), platform=r['handoff_platform'],
                                        title=r['title'], started_at=float(r['started_at'])) for r in rows)
        return self._transaction.run(read, write=False)

    def has_pending_handoffs(self) -> bool:
        return self._transaction.run(lambda s: any(r['handoff_state'] == 'pending' for r in s.workers['handoffs']), write=False)
