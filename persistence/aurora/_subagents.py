"""Subagent lifecycle on typed current-state rows with server-side observed-row predicates."""
from __future__ import annotations

from dataclasses import asdict, replace
import time

from ..authority.subagents import (
    AUTO_RESUME_CANCELLED, AUTO_RESUME_MAX_ATTEMPTS, GATEWAY_SHUTDOWN,
    AutoRefusal, AutoResumeClaim, AutoStart, GiveUpOutcome, SubagentRecord, SubagentState, parent_superseded_note,
)
from ..core.errors import Conflict, PermanentStoreError, StoreUnavailable
from ._state import StateRows
from ._lineage import AuroraLineage
from ._sessions import AuroraSessions
from ._transport import quote

_STATUS = {'running': 'running', 'claimed': 'queued', 'resumable': 'queued',
           'completed': 'completed', 'stopped': 'cancelled', 'superseded': 'cancelled', 'expired': 'failed'}


def _owed(record):
    return bool(record.document.get('auto_promised')) and record.document.get('auto_gave_up') is None


def _record(row):
    if row is None:
        return None
    try:
        value = dict(row['metadata'])
        value['state'] = SubagentState(value['state'])
        record = SubagentRecord(**value)
        if row['run_id'] != record.subagent_id or row['status'] != _STATUS[record.state.value]:
            raise ValueError('Subagent identity/status mismatch')
        return record
    except (KeyError, TypeError, ValueError) as exc:
        raise PermanentStoreError('Invalid typed subagent record') from exc


def _edit(record, *, removes=(), **values):
    document = {k: v for k, v in record.document.items() if k not in removes}
    document.update(values)
    return replace(record, document=document)


class AuroraSubagents:
    def __init__(self, ctx):
        self._ctx = ctx
        self._subagents = StateRows(ctx, 'subagents')

    def get_subagent(self, *, subagent_id):
        return _record(self._subagents.get(subagent_id))

    def give_up_auto_resume(self, *, subagent_id, reason, completion, now=None):
        self._ctx.require_writable()
        result = self._ctx.transport.request('POST', self._subagents.path + '/' + quote(subagent_id) + '/give-up',
            body={**self._subagents.owner.wire(), 'reason': reason,
                  'completion': asdict(completion) if completion is not None else None,
                  'now': time.time() if now is None else now})
        if not isinstance(result, dict) or result.keys() != {'outcome'}:
            raise PermanentStoreError('Invalid typed give-up acknowledgement')
        try:
            return GiveUpOutcome(result['outcome'])
        except (TypeError, ValueError) as exc:
            raise PermanentStoreError('Invalid typed give-up outcome') from exc

    def _records(self):
        return tuple(_record(row) for row in self._subagents.list())

    def _publish(self, record, observed):
        metadata = asdict(record)
        metadata['state'] = record.state.value
        document = record.document
        result = self._subagents.put(record.subagent_id,
            parent_session_id=str(document.get('parent_session_id') or document.get('session_id') or record.subagent_id),
            session_id=document.get('session_id'), status=_STATUS[record.state.value], metadata=metadata,
            ttl_seconds=2592000,
            **({'create_only': True} if observed is None else
               {'expected_metadata': observed['metadata'], 'expected_status': observed['status']}))
        if not isinstance(result, dict) or _record(result) != record:
            raise PermanentStoreError('Invalid typed subagent acknowledgement')

    def _change(self, sid, transition):
        return self._change_observed(sid, transition, self._subagents.get(sid))

    def _change_observed(self, sid, transition, observed):
        # A list row is already a complete observation. The server predicates
        # protect it just like a GET row, including owner stamp and attempts.
        # Only a definitive 409 permits a fresh read and recomputation; unknown
        # write outcomes propagate without replay.
        for _ in range(8):
            record = _record(observed)
            updated, result = transition(record)
            if updated is None or updated == record:
                return result
            try:
                self._publish(updated, observed)
            except Conflict:
                observed = self._subagents.get(sid)
                continue
            return result
        raise StoreUnavailable('Subagent changed repeatedly during transition')

    def put_subagent(self, *, subagent_id, write, expected, limits=None, now=None):
        at = time.time() if now is None else now
        def transition(record):
            if record != expected:
                return None, False
            document = {k: v for k, v in write.document.items()
                        if k not in ('state', 'stop_cause', 'auto_claim', 'auto_cancel')}
            return SubagentRecord(subagent_id=subagent_id, state=SubagentState(write.state), pinned=write.pinned,
                stop_cause=write.stop_cause, owner_pid=write.owner_pid, owner_started_at=write.owner_started_at,
                document=document, created_at=at if record is None else record.created_at,
                updated_at=at, expires_at=write.expires_at), True
        written = self._change(subagent_id, transition)
        if written and limits is not None:
            self.apply_subagent_limits(limits=limits, now=at)
        return written

    def list_inflight_subagents(self):
        return tuple(r for r in self._records() if r.state in (SubagentState.RUNNING, SubagentState.CLAIMED))

    def list_continuable_subagents(self, *, unit_id):
        return tuple(r.subagent_id for r in sorted(self._records(), key=lambda r: r.created_at)
            if r.state == SubagentState.RESUMABLE and r.document.get('unit_id', r.document.get('delegation_id')) == unit_id)

    def list_pinned_subagents(self, *, max_resumable, now=None):
        at = time.time() if now is None else now
        return tuple(sorted((r for r in self._records() if r.pinned and r.state in
            (SubagentState.RESUMABLE, SubagentState.SUPERSEDED, SubagentState.RUNNING, SubagentState.CLAIMED)
            and (r.expires_at is None or r.expires_at > at)), key=lambda r: r.updated_at, reverse=True)[:max(max_resumable, 0)])

    def list_auto_resume_candidates(self, *, owed_only=False):
        return tuple(r for r in sorted(self._records(), key=lambda r: r.updated_at)
            if (r.state == SubagentState.RESUMABLE or r.state == SubagentState.EXPIRED and _owed(r))
            and (not owed_only or _owed(r)))

    def has_owed_subagents(self):
        return any(_owed(r) for r in self.list_auto_resume_candidates())

    def list_waiting_subagents(self, *, now=None):
        at = time.time() if now is None else now
        return tuple(r for r in self.list_auto_resume_candidates(owed_only=True)
                     if r.state == SubagentState.RESUMABLE and (r.expires_at is None or r.expires_at > at))

    def subagent_parent_superseded(self, *, parent_session_id):
        tip = AuroraLineage(self._ctx).tip(parent_session_id)
        parent = AuroraSessions(self._ctx).get(tip)
        return parent_superseded_note(
            parent.end_reason if parent is not None and parent.ended_at is not None else None,
            tip_exists=parent is not None)

    @staticmethod
    def _superseded(record, note, at):
        return replace(_edit(record, removes=('auto_claim',), auto_note=note, auto_promised=False),
                       state=SubagentState.SUPERSEDED, updated_at=at)

    def checkpoint_subagent(self, *, subagent_id, cwd, repo_baselines, now=None):
        at = time.time() if now is None else now
        return self._change(subagent_id, lambda r: (replace(_edit(r, cwd=cwd, repo_baselines=dict(repo_baselines)),
            updated_at=at), True) if r and r.state == SubagentState.RUNNING else (None, False))

    def mark_subagents_gateway_shutdown(self, *, owner_pid):
        count = 0
        for record in self.list_inflight_subagents():
            def transition(r):
                if r and r.state == SubagentState.RUNNING and r.owner_pid == owner_pid:
                    return replace(r, stop_cause=GATEWAY_SHUTDOWN), 1
                return None, 0
            count += self._change(record.subagent_id, transition)
        return count

    def apply_subagent_limits(self, *, limits, subagent_id=None, now=None):
        at = time.time() if now is None else now
        records = self._records()
        retained = {r.subagent_id for r in sorted((r for r in records if r.pinned),
                    key=lambda r: r.updated_at, reverse=True)[:max(limits.max_resumable, 0)]}
        for record in records:
            def transition(r):
                if r is None:
                    return None, None
                if r.expires_at is not None and r.expires_at <= at and r.state in (
                        SubagentState.RESUMABLE, SubagentState.COMPLETED, SubagentState.STOPPED, SubagentState.SUPERSEDED):
                    r = replace(r, pinned=False, state=SubagentState.EXPIRED)
                if r.pinned and r.subagent_id not in retained:
                    r = replace(r, pinned=False)
                return r, None
            self._change(record.subagent_id, transition)
        return self.get_subagent(subagent_id=subagent_id) if subagent_id is not None else None

    def claim_subagent(self, *, subagent_id, expected_state, owner_pid, owner_started_at, now=None):
        at = time.time() if now is None else now
        return self._change(subagent_id, lambda r: (replace(_edit(r, auto_promised=False),
            state=SubagentState.CLAIMED, owner_pid=owner_pid, owner_started_at=owner_started_at, updated_at=at), True)
            if r and r.state == expected_state else (None, False))

    def hand_back_subagent(self, *, subagent_id, state, promised=None, owner_pid=None):
        def transition(r):
            if r is None or r.state != SubagentState.CLAIMED or owner_pid is not None and r.owner_pid != owner_pid:
                return None, None
            target, values = SubagentState(state), {}
            cancel = r.document.get('auto_cancel')
            if cancel:
                values['auto_promised'] = False
                if target == SubagentState.RESUMABLE:
                    target = SubagentState(cancel['state'])
                    values['auto_note'] = cancel.get('note')
            elif promised is not None:
                values['auto_promised'] = bool(promised)
            return replace(_edit(r, removes=('auto_claim', 'auto_cancel'), **values), state=target,
                           pinned=False if target == SubagentState.STOPPED else r.pinned), None
        self._change(subagent_id, transition)

    def note_subagent(self, *, subagent_id, note, state=None, from_states=(SubagentState.RESUMABLE,),
                      unpin=False, unstarted_claim=False, now=None):
        at = time.time() if now is None else now
        def transition(r):
            if r is None or not (r.state in from_states or unstarted_claim and
                    r.state == SubagentState.CLAIMED and r.document.get('auto_claim') is not None):
                return None, False
            values = {'auto_note': note}
            if state in (SubagentState.SUPERSEDED, SubagentState.STOPPED):
                values['auto_promised'] = False
            return replace(_edit(r, removes=('auto_claim',), **values), state=r.state if state is None else SubagentState(state),
                           pinned=False if state and unpin else r.pinned, updated_at=at), True
        return self._change(subagent_id, transition)

    def cancel_expired_subagent(self, *, subagent_id, note, now=None):
        at = time.time() if now is None else now
        return self._change(subagent_id, lambda r: (replace(_edit(r, auto_note=note, auto_promised=False), updated_at=at), True)
            if r and r.state == SubagentState.EXPIRED and _owed(r) else (None, False))

    def cancel_manual_subagent_claim(self, *, subagent_id, state, note, now=None):
        at = time.time() if now is None else now
        return self._change(subagent_id, lambda r: (replace(_edit(r,
            auto_cancel={'state': SubagentState(state).value, 'note': note}), updated_at=at), True)
            if r and r.state == SubagentState.CLAIMED and r.document.get('auto_claim') is None else (None, False))

    def claim_auto_resume(self, *, subagent_id, expected_attempts, parent_session_id, owner_pid, owner_started_at, now=None):
        at = time.time() if now is None else now
        def transition(r):
            if (r is None or r.state != SubagentState.RESUMABLE or r.document.get('auto_off') or not _owed(r)
                    or int(r.document.get('auto_attempts') or 0) != expected_attempts or expected_attempts >= AUTO_RESUME_MAX_ATTEMPTS):
                return None, AutoResumeClaim(record=None, superseded=None)
            note = self.subagent_parent_superseded(parent_session_id=parent_session_id)
            if note:
                return self._superseded(r, note, at), AutoResumeClaim(record=None, superseded=note)
            updated = replace(_edit(r, auto_attempts=expected_attempts+1, auto_last_at=at, auto_claim=str(parent_session_id)),
                state=SubagentState.CLAIMED, owner_pid=owner_pid, owner_started_at=owner_started_at, updated_at=at)
            return updated, AutoResumeClaim(record=updated, superseded=None)
        return self._change(subagent_id, transition)

    def confirm_auto_start(self, *, subagent_id):
        def transition(r):
            if r is None or r.state != SubagentState.CLAIMED or not r.document.get('auto_claim'):
                return None, AUTO_RESUME_CANCELLED
            note = self.subagent_parent_superseded(parent_session_id=r.document['auto_claim'])
            if note:
                return self._superseded(r, note, time.time()), f"{AUTO_RESUME_CANCELLED}: {note}"
            return None, None
        return self._change(subagent_id, transition)

    def start_auto_resumed_run(self, *, subagent_id, write, expected, owner_pid, now=None):
        at = time.time() if now is None else now
        def transition(r):
            if r and r.state == SubagentState.CLAIMED and r.document.get('auto_claim') and r.owner_pid == owner_pid:
                note = self.subagent_parent_superseded(parent_session_id=r.document['auto_claim'])
                if note:
                    updated = self._superseded(r, note, at)
                    return _edit(updated, auto_attempts=max(int(r.document.get('auto_attempts') or 1)-1, 0)), AutoStart(
                        written=False, cancelled=f"{AUTO_RESUME_CANCELLED}: {note}")
                if r != expected:
                    return None, AutoStart(written=False, cancelled=None)
                document = {k: v for k, v in write.document.items()
                            if k not in ('state', 'stop_cause', 'auto_claim', 'auto_cancel')}
                return replace(r, state=SubagentState(write.state), pinned=write.pinned, stop_cause=write.stop_cause,
                    owner_pid=write.owner_pid, owner_started_at=write.owner_started_at, document=document,
                    updated_at=at, expires_at=write.expires_at), AutoStart(written=True, cancelled=None)
            if r and r.state in (SubagentState.STOPPED, SubagentState.SUPERSEDED):
                return _edit(r, auto_attempts=max(int(r.document.get('auto_attempts') or 1)-1, 0)), AutoStart(
                    written=False, cancelled=f"{AUTO_RESUME_CANCELLED}: {r.document.get('auto_note') or 'its parent stopped it'}")
            return None, AutoStart(written=False, cancelled=f"{AUTO_RESUME_CANCELLED}: the record moved ({r.state.value if r else 'gone'})")
        return self._change(subagent_id, transition)

    def settle_auto_refusal(self, *, subagent_id, kind, attempts, note, owner_pid):
        def transition(r):
            if r is None:
                return None, None
            values = {'auto_attempts': attempts} if kind in (AutoRefusal.CANCELLED, AutoRefusal.TRANSIENT) else {'auto_off': note}
            if kind != AutoRefusal.CANCELLED:
                values['auto_note'] = note
            return replace(_edit(r, removes=('auto_claim',), **values), state=SubagentState.RESUMABLE
                if r.state == SubagentState.CLAIMED and r.owner_pid == owner_pid else r.state), None
        self._change(subagent_id, transition)

    def dismiss_subagent(self, *, expected, note, now=None):
        at = time.time() if now is None else now
        def transition(r):
            if r is None or r != expected:
                return None, None
            if r.state == SubagentState.CLAIMED and r.document.get('auto_claim') is None:
                return replace(_edit(r, auto_cancel={'state': 'stopped', 'note': note}), updated_at=at), 'recorded'
            if r.state in (SubagentState.RESUMABLE, SubagentState.SUPERSEDED) or (
                    r.state == SubagentState.CLAIMED and r.document.get('auto_claim') is not None):
                return replace(_edit(r, removes=('auto_claim',), auto_note=note, auto_promised=False),
                               state=SubagentState.STOPPED, pinned=False, updated_at=at), 'dismissed'
            if r.state == SubagentState.EXPIRED and _owed(r):
                return replace(_edit(r, auto_note=note, auto_promised=False), updated_at=at), 'dismissed'
            return None, None
        return self._change(expected.subagent_id, transition)