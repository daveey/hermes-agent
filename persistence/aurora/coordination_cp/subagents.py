"""SQL-free public resumable-subagent ledger on the original CP graph.

Aurora has never resolved parent supersession from a local sessions table: its
existing override remains a handle check returning None. All other rows, debts,
claims and give-up completions retain their original single-publication boundary.
"""
from __future__ import annotations

import json
import time
from collections.abc import Mapping, Sequence
from typing import Literal

from ...authority.subagents import (
    AUTO_RESUME_CANCELLED, AUTO_RESUME_MAX_ATTEMPTS, GATEWAY_SHUTDOWN, AutoRefusal, AutoResumeClaim, AutoStart,
    DelegationRoute, GaveUpCompletion, GiveUpOutcome, SubagentLimits, SubagentRecord, SubagentState, SubagentWrite,
)
from ...core.identity import DelegationId, JsonValue, SessionId
from ...core.errors import PermanentStoreError
from .._base import Context
from . import subagent_rows as sr
from .delegations import find as delegation
from .json_extract import extract
from .json_records import document, edit, nested, scalar
from .transaction import GraphTransaction

__all__ = ['CPSubagents']


def _at(now):
    return time.time() if now is None else now


def _edit(row, *, removes=(), **values):
    row['record_json'] = edit(row['record_json'], sets=tuple((k, scalar(v)) for k, v in values.items()), removes=removes)


def _auto(row) -> bool:
    record = sr.record(row)
    return record is not None and record.state == SubagentState.CLAIMED and bool(record.document.get('auto_claim'))


def _note(row, *, state, note, now, from_states=(SubagentState.RESUMABLE,), unpin=False, unstarted_claim=False):
    if row is None or not (row['state'] in from_states or unstarted_claim and row['state'] == 'claimed'
                           and extract(row['record_json'], 'auto_claim') is not None):
        return False
    values = {'auto_note': note}
    if state in (SubagentState.SUPERSEDED, SubagentState.STOPPED):
        values['auto_promised'] = False
    _edit(row, removes=('auto_claim',), **values)
    row['updated_at'] = now
    if state:
        row['state'] = SubagentState(state).value
        if unpin:
            row['pinned'] = 0
    return True


def _cancel_expired(row, note, now):
    if row is None or row['state'] != 'expired' or not sr.owed(row):
        return False
    _edit(row, auto_note=note, auto_promised=False)
    row['updated_at'] = now
    return True


def _cancel_manual(row, state, note, now):
    if row is None or row['state'] != 'claimed' or extract(row['record_json'], 'auto_claim') is not None:
        return False
    # json_object has its own JSON subtype, unlike a string parameter.
    raw = '{"state":'+scalar(SubagentState(state).value)+',"note":'+scalar(note)+'}'
    row['record_json'] = edit(row['record_json'], sets=(('auto_cancel', raw),))
    row['updated_at'] = now
    return True


def _refund(row):
    value = extract(row['record_json'], 'auto_attempts')
    if value is None:
        value = 1
    elif isinstance(value, str):
        # SQLite subtraction performs numeric coercion of a text operand.
        value = sr.numeric(value)
    _edit(row, auto_attempts=max(value-1, 0))


class _RouteMoved(Exception):
    pass


class CPSubagents:
    def __init__(self, transaction: GraphTransaction, ctx: Context | None = None) -> None:
        self._transaction, self._ctx = transaction, ctx
        self._ledger_transaction = transaction

    def get_subagent(self, *, subagent_id: str) -> SubagentRecord | None:
        return self._ledger_transaction.run(lambda s: sr.record(sr.find(s, subagent_id)), write=False)

    def list_inflight_subagents(self) -> tuple[SubagentRecord, ...]:
        return self._ledger_transaction.run(lambda s: tuple(sr.record(r) for r in sr.rows(s) if r['state'] in ('running', 'claimed')), write=False)

    def list_continuable_subagents(self, *, unit_id: str) -> tuple[str, ...]:
        def reduce(state):
            selected = []
            for row in sorted(sr.rows(state), key=lambda r: r['created_at']):
                unit = extract(row['record_json'], 'unit_id')
                unit = extract(row['record_json'], 'delegation_id') if unit is None else unit
                if row['state'] == 'resumable' and unit == unit_id:
                    selected.append(row['subagent_id'])
            return tuple(selected)
        return self._ledger_transaction.run(reduce, write=False)

    def list_pinned_subagents(self, *, max_resumable: int, now: float | None = None) -> tuple[SubagentRecord, ...]:
        at = _at(now)
        return self._ledger_transaction.run(lambda s: tuple(sr.record(r) for r in sorted((r for r in sr.rows(s)
            if r['pinned'] == 1 and r['state'] in ('resumable', 'superseded', 'running', 'claimed')
            and (r['expires_at'] is None or r['expires_at'] > at)), key=lambda r: r['updated_at'], reverse=True)[:max(max_resumable, 0)]), write=False)

    def list_auto_resume_candidates(self, *, owed_only: bool = False) -> tuple[SubagentRecord, ...]:
        return self._ledger_transaction.run(lambda s: tuple(sr.record(r) for r in sorted(sr.rows(s), key=lambda r: r['updated_at'])
            if (r['state'] == 'resumable' or r['state'] == 'expired' and sr.owed(r)) and (not owed_only or sr.owed(r))), write=False)

    def has_owed_subagents(self) -> bool:
        return self._ledger_transaction.run(lambda s: any(r['state'] in ('resumable', 'expired') and sr.owed(r) for r in sr.rows(s)), write=False)

    def list_waiting_subagents(self, *, now: float | None = None) -> tuple[SubagentRecord, ...]:
        at = _at(now)
        return self._ledger_transaction.run(lambda s: tuple(sr.record(r) for r in sr.rows(s) if r['state'] == 'resumable' and sr.owed(r)
            and (r['expires_at'] is None or r['expires_at'] > at)), write=False)

    def subagent_parent_superseded(self, *, parent_session_id: SessionId) -> str | None:
        del parent_session_id
        self._ledger_transaction.ensure_open()
        return None

    def get_delegation_route(self, *, delegation_id: DelegationId) -> DelegationRoute | None:
        def reduce(state):
            row = delegation(state, str(delegation_id))
            if row is None:
                return None
            return DelegationRoute(delegation_id=DelegationId(str(delegation_id)), origin_session=row['origin_session'],
                origin_ui_session_id=row['origin_ui_session_id'], parent_session_id=row['parent_session_id'],
                origin_session_id=row['origin_session_id'] or '', task=json.loads(row['task_json']) if row['task_json'] else None,
                result=json.loads(row['result_json']) if row['result_json'] else None,
                dispatched_at=row['dispatched_at'], updated_at=row['updated_at'])
        return self._ledger_transaction.run(reduce, write=False)

    def put_subagent(self, *, subagent_id: str, write: SubagentWrite, expected: SubagentRecord | None,
            limits: SubagentLimits | None = None, now: float | None = None) -> bool:
        at = _at(now)
        def reduce(state):
            if sr.record(sr.find(state, subagent_id)) != expected:
                return False
            sr.upsert(state, subagent_id, write, at)
            if limits is not None:
                sr.apply_limits(state, limits, at)
            return True
        return self._ledger_transaction.run(reduce, write=True)

    def checkpoint_subagent(self, *, subagent_id: str, cwd: str, repo_baselines: Mapping[str, JsonValue], now: float | None = None) -> bool:
        at, raw = _at(now), document(json.dumps(repo_baselines))[0]
        def reduce(state):
            row = sr.find(state, subagent_id)
            if row is None or row['state'] != 'running':
                return False
            row['record_json'] = edit(row['record_json'], sets=(('cwd', scalar(cwd)), ('repo_baselines', raw)))
            row['updated_at'] = at
            return True
        return self._ledger_transaction.run(reduce, write=True)

    def mark_subagents_gateway_shutdown(self, *, owner_pid: int) -> int:
        if self._ctx is not None:
            # Use the parent handle, not the ledger's whole-domain CAS. This
            # command neither acquires an epoch nor rewrites unrelated rows.
            with self._transaction._lock:
                self._transaction.ensure_open(write=True)
                result = self._transaction.client.call('subagents/gateway-shutdown',
                    owner_pid=owner_pid, preserve_epoch=self._transaction.preserve_epoch)
            if (result.keys() != {'revision', 'updated'}
                    or type(result['revision']) is not int or not 0 < result['revision'] < 2**63
                    or type(result['updated']) is not int or not 0 <= result['updated'] < 2**63):
                raise PermanentStoreError('Invalid physical shutdown acknowledgement')
            return result['updated']
        # Explicit graph-only injection remains a compatibility fixture; a
        # refused physical command must never fall back to this reducer.
        def reduce(state):
            selected = [r for r in sr.rows(state) if r['state'] == 'running' and r['owner_pid'] == owner_pid]
            for row in selected:
                row['stop_cause'] = GATEWAY_SHUTDOWN
            return len(selected)
        return self._ledger_transaction.run(reduce, write=True)

    def apply_subagent_limits(self, *, limits: SubagentLimits, subagent_id: str | None = None, now: float | None = None) -> SubagentRecord | None:
        at = _at(now)
        def reduce(state):
            sr.apply_limits(state, limits, at)
            return None if subagent_id is None else sr.record(sr.find(state, subagent_id))
        return self._ledger_transaction.run(reduce, write=True)

    def claim_subagent(self, *, subagent_id: str, expected_state: SubagentState, owner_pid: int,
            owner_started_at: int | None, now: float | None = None) -> bool:
        at = _at(now)
        def reduce(state):
            row = sr.find(state, subagent_id)
            if row is None or row['state'] != SubagentState(expected_state).value:
                return False
            _edit(row, auto_promised=False)
            row.update(state='claimed', owner_pid=owner_pid, owner_started_at=owner_started_at, updated_at=at)
            return True
        return self._ledger_transaction.run(reduce, write=True)

    def hand_back_subagent(self, *, subagent_id: str, state: SubagentState, promised: bool | None = None, owner_pid: int | None = None) -> None:
        def reduce(snapshot):
            target, hand_promised = SubagentState(state).value, promised
            row = sr.find(snapshot, subagent_id)
            if row is None or row['state'] != 'claimed' or owner_pid is not None and row['owner_pid'] != owner_pid:
                return
            cancel_state = nested(row['record_json'], 'auto_cancel', 'state')
            values = {}
            if cancel_state:
                hand_promised = False
                if target == 'resumable':
                    target = cancel_state
                    values['auto_note'] = nested(row['record_json'], 'auto_cancel', 'note')
                    if target == 'stopped':
                        row['pinned'] = 0
            if hand_promised is not None:
                values['auto_promised'] = bool(hand_promised)
            _edit(row, removes=('auto_claim', 'auto_cancel'), **values)
            row['state'] = target
        self._ledger_transaction.run(reduce, write=True)

    def note_subagent(self, *, subagent_id: str, note: str, state: SubagentState | None = None,
            from_states: Sequence[SubagentState] = (SubagentState.RESUMABLE,), unpin: bool = False,
            unstarted_claim: bool = False, now: float | None = None) -> bool:
        at = _at(now)
        return self._ledger_transaction.run(lambda s: _note(sr.find(s, subagent_id), state=state, note=note, now=at,
            from_states=from_states, unpin=unpin, unstarted_claim=unstarted_claim), write=True)

    def cancel_expired_subagent(self, *, subagent_id: str, note: str, now: float | None = None) -> bool:
        at = _at(now)
        return self._ledger_transaction.run(lambda s: _cancel_expired(sr.find(s, subagent_id), note, at), write=True)

    def cancel_manual_subagent_claim(self, *, subagent_id: str, state: Literal[SubagentState.STOPPED, SubagentState.SUPERSEDED],
            note: str, now: float | None = None) -> bool:
        at = _at(now)
        return self._ledger_transaction.run(lambda s: _cancel_manual(sr.find(s, subagent_id), state, note, at), write=True)

    def claim_auto_resume(self, *, subagent_id: str, expected_attempts: int, parent_session_id: SessionId,
            owner_pid: int, owner_started_at: int | None, now: float | None = None) -> AutoResumeClaim:
        at, parent = _at(now), str(parent_session_id)
        def reduce(state):
            row = sr.find(state, subagent_id)
            record = sr.record(row)
            if (record is None or record.state != SubagentState.RESUMABLE or record.document.get('auto_off')
                    or not record.document.get('auto_promised') or int(record.document.get('auto_attempts') or 0) != expected_attempts
                    or expected_attempts >= AUTO_RESUME_MAX_ATTEMPTS):
                return AutoResumeClaim(record=None, superseded=None)
            _edit(row, auto_attempts=expected_attempts+1, auto_last_at=at, auto_claim=parent)
            row.update(state='claimed', owner_pid=owner_pid, owner_started_at=owner_started_at, updated_at=at)
            return AutoResumeClaim(record=sr.record(row), superseded=None)
        return self._ledger_transaction.run(reduce, write=True)

    def confirm_auto_start(self, *, subagent_id: str) -> str | None:
        return self._ledger_transaction.run(lambda s: None if _auto(sr.find(s, subagent_id)) else AUTO_RESUME_CANCELLED, write=True)

    def start_auto_resumed_run(self, *, subagent_id: str, write: SubagentWrite, expected: SubagentRecord,
            owner_pid: int, now: float | None = None) -> AutoStart:
        at = _at(now)
        def reduce(state):
            row = sr.find(state, subagent_id)
            record = sr.record(row)
            if row is not None and _auto(row) and row['owner_pid'] == owner_pid:
                if record != expected:
                    return AutoStart(written=False, cancelled=None)
                sr.upsert(state, subagent_id, write, at)
                return AutoStart(written=True, cancelled=None)
            if record is not None and record.state in (SubagentState.STOPPED, SubagentState.SUPERSEDED):
                reason = record.document.get('auto_note') or 'its parent stopped it'
                _refund(row)
                return AutoStart(written=False, cancelled=f'{AUTO_RESUME_CANCELLED}: {reason}')
            return AutoStart(written=False, cancelled=f"{AUTO_RESUME_CANCELLED}: the record moved ({record.state.value if record else 'gone'})")
        return self._ledger_transaction.run(reduce, write=True)

    def settle_auto_refusal(self, *, subagent_id: str, kind: AutoRefusal, attempts: int, note: str, owner_pid: int) -> None:
        def reduce(state):
            row = sr.find(state, subagent_id)
            if row is None:
                return
            values = {'auto_attempts': attempts} if kind in (AutoRefusal.CANCELLED, AutoRefusal.TRANSIENT) else {'auto_off': note}
            if kind != AutoRefusal.CANCELLED:
                values['auto_note'] = note
            _edit(row, removes=('auto_claim',), **values)
            if row['state'] == 'claimed' and row['owner_pid'] == owner_pid:
                row['state'] = 'resumable'
        self._ledger_transaction.run(reduce, write=True)

    def give_up_auto_resume(self, *, subagent_id: str, reason: str, completion: GaveUpCompletion | None,
            now: float | None = None) -> GiveUpOutcome:
        at = _at(now)
        def reduce(state):
            row = sr.find(state, subagent_id)
            if row is None or row['state'] not in ('resumable', 'expired') or not sr.owed(row):
                return GiveUpOutcome.NOT_OWED
            _edit(row, auto_gave_up=reason, auto_off=reason, auto_note=reason)
            row['updated_at'] = at
            if completion is None:
                return GiveUpOutcome.NO_ROUTE
            unit = delegation(state, str(completion.unit_id))
            if unit is None:
                return GiveUpOutcome.NO_ROUTE
            if unit['updated_at'] != completion.unit_updated_at:
                raise _RouteMoved
            _insert_completion(state, completion, at)
            return GiveUpOutcome.RECORDED
        try:
            return self._ledger_transaction.run(reduce, write=True)
        except _RouteMoved:
            return GiveUpOutcome.ROUTE_MOVED

    def supersede_subagents_for_session(self, *, note: str, session_key: str = '', origin_ui_session_id: str = '',
            parent_session_id: str = '', promised_only: bool = False) -> int:
        selectors = [(k, v) for k, v in (('origin_session', session_key), ('origin_ui_session_id', origin_ui_session_id),
                     ('parent_session_id', parent_session_id)) if v]
        if not selectors:
            return 0
        at = time.time()
        def reduce(state):
            units = {r['delegation_id'] for r in state.ledger['delegations'] if any(r[k] == v for k, v in selectors)}
            selected = [r for r in sr.rows(state) if (r['state'] == 'claimed'
                or r['state'] == 'resumable' and (not promised_only or sr.owed(r)) or r['state'] == 'expired' and sr.owed(r))
                and extract(r['record_json'], 'unit_id') in units]
            return sum(_note(r, state=SubagentState.SUPERSEDED, note=note, now=at, unstarted_claim=True)
                or _cancel_expired(r, note, at) or _cancel_manual(r, SubagentState.SUPERSEDED, note, at) for r in selected)
        return self._ledger_transaction.run(reduce, write=True)

    def dismiss_subagent(self, *, expected: SubagentRecord, note: str, now: float | None = None) -> Literal['dismissed', 'recorded'] | None:
        at = _at(now)
        def reduce(state):
            row = sr.find(state, expected.subagent_id)
            record = sr.record(row)
            if record is None or record != expected:
                return None
            if record.state == SubagentState.CLAIMED and not record.document.get('auto_claim'):
                return 'recorded' if _cancel_manual(row, SubagentState.STOPPED, note, at) else None
            done = _note(row, state=SubagentState.STOPPED, note=note, now=at, from_states=(SubagentState.RESUMABLE, SubagentState.SUPERSEDED),
                         unpin=True, unstarted_claim=True) or _cancel_expired(row, note, at)
            return 'dismissed' if done else None
        return self._ledger_transaction.run(reduce, write=True)


def _insert_completion(state, completion, now):
    evt, result = completion.event, completion.result
    did = sr.text_affinity(evt['delegation_id'])
    if delegation(state, did) is not None:
        return
    task = {k: evt.get(k) for k in ('goal', 'goals', 'context', 'toolsets', 'role', 'model', 'is_batch')}
    state.ledger['delegations'].append(dict(delegation_id=did, origin_session=sr.text_affinity(evt.get('session_key') or ''),
        origin_ui_session_id=sr.text_affinity(evt.get('origin_ui_session_id') or ''), parent_session_id=sr.text_affinity(evt.get('parent_session_id')), state='failed',
        dispatched_at=sr.real_affinity(evt.get('dispatched_at') or now), completed_at=sr.real_affinity(evt.get('completed_at') or now), updated_at=now,
        event_json=json.dumps(evt), result_json=json.dumps(result), delivery_state='pending', delivery_attempts=0,
        delivered_at=None, owner_pid=completion.owner_pid, owner_started_at=completion.owner_started_at,
        task_json=json.dumps(task), origin_session_id=sr.text_affinity(evt.get('origin_session_id') or ''), owner_execution_id=None,
        delivery_claim=None, delivery_claimed_at=None))
