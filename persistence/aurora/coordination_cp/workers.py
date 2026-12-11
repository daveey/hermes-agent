"""Public worker repository using pure graph reducers, never SQL callbacks.

Reuse the existing typed public payload wrappers only. Every SQL-bearing entry
point and handler is replaced; this object has no LocalCoordination/store slot.
Receipts, epoch, lease/ledger effects and worker status publish in one graph CAS.
"""
from __future__ import annotations

import json
import secrets
import time

from process_identity import holder_process_is_dead
from session_rules.session_ids import new_session_id

from ...authority.coordination import COMPLETION_DELIVERIES, DELEGATION_COMPLETION_STATUSES, DELEGATION_EVENT_KEYS, DELEGATION_MAX_DELIVERY_ATTEMPTS, DELEGATION_ROUTE_KEYS, DELEGATION_TASK_KEYS
from ...authority.vocabulary import admission_fingerprint
from ...core.errors import AuthorityRefusal, FenceStale, StaleFenceKind
from ...core.identity import SessionId
from ...workers.delegations import WorkerDelegationPayload
from ...workers.executions import ChildExecution, ChildReservation, WorkerExecutionId, WorkerKind
from ...workers.vocabulary import CHILD_SEPARATOR
from .._base import Context, refuse
from .._worker_api import AuroraWorkerExecutions, _number, _REMOTE_ONLY_OPS, _shape, _text, _validate_lease_payload
from . import worker_state as ws
from .delegations import clear_claim, find
from .hygiene import turn_key
from .transaction import GraphTransaction

__all__ = ['CPWorkerExecutions']


def _owned(state, sid, eid, did):
    row = find(state, _text(did, max_len=512))
    if row is None:
        raise AuthorityRefusal('not_found')
    if row['parent_session_id'] != sid or row['owner_execution_id'] != eid:
        raise AuthorityRefusal('permission_denied')
    return row


def _lease(state, sid, payload, operation, now, dead):
    compression = operation.startswith('compression')
    table, column = ('compression_locks', 'session_id') if compression else ('turn_leases', 'conversation_id')
    rows = state.workers[table]
    if operation == 'compression.lock.holder':
        if payload:
            raise AuthorityRefusal('invalid_params')
        row = next((r for r in rows if r[column] == sid and r['expires_at'] >= now), None)
        return {'value': row['holder'] if row else None}
    if operation.endswith('cleanup'):
        _shape(payload, {'target', 'holder'})
        target, holder = _text(payload['target']), _text(payload['holder'])
        if turn_key(state, target) != turn_key(state, sid):
            raise AuthorityRefusal('permission_denied')
        key = target if compression else turn_key(state, sid)
        rows[:] = [r for r in rows if not (r[column] == key and r['holder'] == holder)]
        return {'value': None} if compression else {'released': True}
    holder, ttl = _validate_lease_payload(payload)
    key = sid if compression else turn_key(state, sid)
    row = next((r for r in rows if r[column] == key), None)
    if operation.endswith('acquire'):
        expired = row is not None and (row['expires_at'] < now if compression else row['expires_at'] <= now)
        if row is not None and (expired or row['holder'] in dead):
            rows.remove(row)
            row = None
        if row is None:
            row = {column: key, 'holder': holder, 'acquired_at': now, 'expires_at': now+ttl}
            rows.append(row)
        value = row['holder'] == holder
    else:
        value = row is not None and row['holder'] == holder
        if value:
            row['expires_at'] = now+ttl
    return {'value': value}


def _finish(state, sid, payload, now, dead):
    if payload:
        raise AuthorityRefusal('invalid_params')
    return {'status': 'terminal'}


class CPWorkerExecutions(AuroraWorkerExecutions):
    def __init__(
        self,
        transaction: GraphTransaction,
        *,
        remote_ctx: Context | None = None,
    ) -> None:
        if remote_ctx is not None and remote_ctx.coordination_owner is not None:
            raise ValueError('remote_ctx must use unowned AuroraTransport')
        self._transaction = transaction
        self._remote_ctx = remote_ctx

    def _check_remote_epoch(self, epoch: int) -> bool:
        if self._remote_ctx is None:
            return False
        if type(epoch) is not int or epoch < 1:
            raise FenceStale(StaleFenceKind.STALE_EPOCH, 'runtime_epoch', 'singleton')
        self._transaction.ensure_open(write=True)
        self._remote_ctx.require_writable()
        out = self._remote_ctx.transport.request(
            'GET',
            '/v1/runtime/epochs/latest',
            query={'profile_name': self._remote_ctx.profile, **self._remote_ctx.runtime_fields()},
            entity='runtime_epoch',
        )
        current = (out or {}).get('epoch')
        if type(current) is not int or current != epoch:
            raise FenceStale(StaleFenceKind.STALE_EPOCH, 'runtime_epoch', 'singleton')
        return True

    def _apply_receipt(self, *, epoch, execution_id, session_id, generation, sequence, operation, payload, handlers):
        if type(sequence) is not int or sequence < 1 or not isinstance(operation, str):
            raise AuthorityRefusal('invalid_params')
        if operation not in handlers:
            if operation in _REMOTE_ONLY_OPS:
                refuse(f'{self._name}.{operation}')
            raise AuthorityRefusal('invalid_params')
        assignment = ws.Assignment(epoch, execution_id, session_id, generation)
        receipt = ws.Receipt.prepare(assignment, sequence, operation, payload)
        def prepare(state):
            remote_fenced = self._check_remote_epoch(epoch)
            now = time.time()
            holders = {r['holder'] for table in ('turn_leases', 'compression_locks') for r in state.workers[table]}
            dead = frozenset(h for h in holders if holder_process_is_dead(h))
            return lambda s: ws.apply_receipt(
                s,
                receipt,
                lambda cut, sid, p: handlers[operation](cut, sid, p, now, dead),
                check_authority_epoch=not remote_fenced,
            )
        return self._transaction.run_prepared(prepare, write=True)

    def _local_handlers(self):
        operations = ('turn.acquire', 'turn.renew', 'turn.cleanup', 'compression.lock.acquire', 'compression.lock.renew',
                      'compression.lock.holder', 'compression.cleanup')
        def handler(operation):
            return lambda state, sid, p, now, dead: _lease(state, sid, p, operation, now, dead)
        return {'execution.finish': _finish, **{operation: handler(operation) for operation in operations}}

    def register(self, *, epoch, execution_id, session_id, generation, kind, adoption_secret, require_idle=False):
        del require_idle
        eid, sid = _text(execution_id), _text(session_id)
        try:
            kind = WorkerKind(getattr(kind, 'value', kind))
        except (ValueError, TypeError):
            raise AuthorityRefusal('invalid_params') from None
        digest = ws.secret_digest(adoption_secret)
        assignment = ws.Assignment(epoch, eid, sid, generation)
        def prepare(_state):
            remote_fenced = self._check_remote_epoch(epoch)
            return lambda s: ws.register(s, assignment, kind, digest, check_authority_epoch=not remote_fenced)
        return self._transaction.run_prepared(prepare, write=True)

    def adopt(self, *, epoch, execution_id, session_id, generation, adoption_secret):
        digest = ws.secret_digest(adoption_secret)
        assignment = ws.Assignment(epoch, execution_id, session_id, generation)
        def prepare(_state):
            remote_fenced = self._check_remote_epoch(epoch)
            return lambda s: ws.adopt(s, assignment, digest, check_authority_epoch=not remote_fenced)
        return self._transaction.run_prepared(prepare, write=True)

    def verify_claim(self, *, execution_id, session_id, generation, adoption_secret):
        digest = ws.secret_digest(adoption_secret)
        assignment = ws.Assignment(0, execution_id, session_id, generation)
        return self._transaction.run(lambda s: ws.verify(s, assignment, digest), write=False)

    def execution_session(self, *, execution_id):
        if not execution_id:
            return None
        return self._transaction.run(lambda s: next((SessionId(r['session_id']) for r in s.workers['executions']
            if r['execution_id'] == execution_id), None), write=False)

    def has_live_worker(self):
        return self._transaction.run(lambda s: any(r['status'] != 'terminal' for r in s.workers['executions']), write=False)

    def claim_origin(self, *, execution_id, session_id):
        del execution_id
        self._transaction.ensure_open()
        return session_id

    def publication_target(self, *, execution_id, session_id, generation, sequence, operation, payload):
        del execution_id, generation, sequence, operation, payload
        self._transaction.ensure_open()
        return session_id

    def reserve_child(self, *, epoch, execution_id, session_id, generation, sequence, secret, profile_id, pid, birth,
            principal, max_concurrent_children, max_spawn_depth, refused=None):
        payload = secret.payload if isinstance(secret, WorkerDelegationPayload) else {'secret': secret}
        child_sid, suffix = new_session_id(), secrets.token_hex(8)
        def handler(state, sid, p, now, dead):
            sec = p.get('secret') if isinstance(p, dict) else None
            if not isinstance(p, dict) or set(p) != {'secret'} or not isinstance(sec, str) or not 16 <= len(sec) <= 256:
                raise AuthorityRefusal('invalid_params')
            prefix = str(execution_id)+CHILD_SEPARATOR
            hi = str(execution_id)+CHILD_SEPARATOR[:-1]+';'
            live = sum(prefix <= r['execution_id'] < hi and '/' not in r['execution_id'][len(prefix):]
                and r['status'] != 'terminal' for r in state.workers['executions'])
            refusal = refused
            if refusal is None and prefix.count(CHILD_SEPARATOR) > max_spawn_depth:
                refusal = 'delegation_depth_exceeded'
            if refusal is None and live >= max_concurrent_children:
                refusal = 'delegation_capacity'
            if refusal is not None:
                return {'refused': refusal}
            eid = prefix+suffix
            scope = dict(profile_id=profile_id, pid=pid, birth=birth, session_id=child_sid, execution_id=eid, generation=0, secret=sec)
            claim = admission_fingerprint(canonical_target=child_sid, payload=scope | {'principal': principal})
            if any(r['execution_id'] == eid for r in state.workers['executions']):
                raise AuthorityRefusal('admission_conflict')
            state.workers['executions'].append(dict(execution_id=eid, session_id=child_sid, kind='child', owner_epoch=epoch,
                generation=0, status='running', adoption_digest=ws.secret_digest(claim), last_sequence=0))
            return {'child': {'session_id': child_sid, 'execution_id': eid, 'generation': 0}}
        result = self._apply_receipt(epoch=epoch, execution_id=execution_id, session_id=session_id, generation=generation,
            sequence=sequence, operation='child.reserve', payload=payload, handlers={'child.reserve': handler})
        child = result.get('child')
        return ChildReservation(refused=result['refused']) if child is None else ChildReservation(child=ChildExecution(
            session_id=SessionId(child['session_id']), execution_id=WorkerExecutionId(child['execution_id']), generation=child['generation']))

    def _ledger(self, operation, payload, *, epoch, execution_id, session_id, generation, sequence, worker_pid,
            worker_birth, owner_started_at=None, probe_refused=None):
        del worker_birth
        eid = str(execution_id)
        def dispatch(state, sid, p, now, dead):
            _shape(p, {'delegation_id', 'task', 'dispatched_at', *DELEGATION_ROUTE_KEYS})
            did = _text(p['delegation_id'], max_len=512)
            _number(p['dispatched_at'])
            if not isinstance(p['task'], dict) or set(p['task'])-DELEGATION_TASK_KEYS:
                raise AuthorityRefusal('invalid_params')
            if p['parent_session_id'] != sid or p['origin_ui_session_id'] not in ('', sid) or p['origin_session_id'] not in ('', sid):
                raise AuthorityRefusal('permission_denied')
            if find(state, did) is not None:
                _owned(state, sid, eid, did)
                raise AuthorityRefusal('admission_conflict')
            if probe_refused is not None:
                raise AuthorityRefusal(probe_refused)
            state.ledger['delegations'].append(dict(delegation_id=did, origin_session=p['session_key'], origin_ui_session_id=p['origin_ui_session_id'],
                parent_session_id=sid, state='running', dispatched_at=p['dispatched_at'], completed_at=None, updated_at=now,
                event_json=None, result_json=None, delivery_state='pending', delivery_attempts=0, delivered_at=None,
                owner_pid=worker_pid, owner_started_at=owner_started_at, task_json=json.dumps(p['task']),
                origin_session_id=p['origin_session_id'], owner_execution_id=eid, delivery_claim=None, delivery_claimed_at=None))
            return {'value': None}
        def complete(state, sid, p, now, dead):
            _shape(p, {'event', 'result'} | ({'delivery'} if 'delivery' in p else set()))
            event, delivery = p['event'], p.get('delivery', 'pending')
            if (delivery not in COMPLETION_DELIVERIES or not isinstance(event, dict) or set(event)-DELEGATION_EVENT_KEYS
                    or not isinstance(p['result'], dict) or event.get('type') != 'async_delegation'
                    or event.get('status') not in DELEGATION_COMPLETION_STATUSES):
                raise AuthorityRefusal('invalid_params')
            row = _owned(state, sid, eid, event.get('delegation_id'))
            if any(event.get(key, '') != (row[col] or '') for key, col in DELEGATION_ROUTE_KEYS.items()):
                raise AuthorityRefusal('permission_denied')
            _number(event.get('completed_at'))
            if row['state'] != 'running':
                raise AuthorityRefusal('admission_conflict')
            row.update(state=event['status'], completed_at=event['completed_at'], updated_at=now,
                event_json=json.dumps(event), result_json=json.dumps(p['result']), delivery_state=delivery)
            return {'value': None}
        def child(state, sid, p, now, dead):
            _shape(p, {'delegation_id', 'entry'})
            row = _owned(state, sid, eid, p['delegation_id'])
            entry = p['entry']
            if not isinstance(entry, dict) or type(entry.get('task_index')) is not int or entry['task_index'] < 0:
                raise AuthorityRefusal('invalid_params')
            if row['state'] == 'running':
                previous = json.loads(row['result_json'] or '{}')
                results = [item for item in previous.get('results', []) if item.get('task_index') != entry['task_index']]
                results.append(entry)
                row.update(result_json=json.dumps({'results': results, 'partial': True}), updated_at=now)
            return {'value': None}
        def read(state, sid, p, now, dead):
            _shape(p, {'delegation_id'})
            row = _owned(state, sid, eid, p['delegation_id'])
            return {'value': {key: row[key] for key in ('delegation_id', 'origin_session', 'state', 'dispatched_at',
                'completed_at', 'delivery_state', 'delivery_attempts', 'origin_session_id')}
                | {'result': json.loads(row['result_json']) if row['result_json'] else None}}
        def claim(state, sid, p, now, dead):
            _shape(p, {'delegation_id', 'claim_id'})
            row = _owned(state, sid, eid, p['delegation_id'])
            cid = _text(p['claim_id'], max_len=512)
            value = (row['state'] != 'running' and row['delivery_state'] == 'pending' and (row['delivery_claim'] is None
                or row['delivery_claimed_at'] is not None and row['delivery_claimed_at'] < now-300))
            if value:
                row.update(delivery_claim=cid, delivery_claimed_at=now, delivery_attempts=row['delivery_attempts']+1, updated_at=now)
            return {'value': value}
        def settle(action):
            def handler(state, sid, p, now, dead):
                _shape(p, {'delegation_id', 'claim_id'})
                row = _owned(state, sid, eid, p['delegation_id'])
                cid = _text(p['claim_id'], max_len=512)
                if row['delivery_state'] != 'pending' or row['delivery_claim'] != cid:
                    return {'value': False}
                delivery = 'pending'
                if action == 'ack':
                    delivery = 'delivered'
                    row['delivered_at'] = now
                elif action == 'drop' or action == 'release' and row['delivery_attempts'] >= DELEGATION_MAX_DELIVERY_ATTEMPTS:
                    delivery = 'dropped'
                elif action == 'defer':
                    row['delivery_attempts'] = max(0, row['delivery_attempts']-1)
                clear_claim(row, now, delivery)
                return {'value': True}
            return handler
        def unscheduled(state, sid, p, now, dead):
            _shape(p, {'delegation_id'})
            row = _owned(state, sid, eid, p['delegation_id'])
            state.ledger['delegations'].remove(row)
            return {'value': None}
        handlers = {'delegation.dispatch': dispatch, 'delegation.complete': complete, 'delegation.child': child,
            'delegation.read': read, 'delegation.claim': claim, 'delegation.unscheduled': unscheduled,
            **{'delegation.'+action: settle(action) for action in ('ack', 'drop', 'defer', 'release')}}
        return self._apply_receipt(epoch=epoch, execution_id=execution_id, session_id=session_id, generation=generation,
            sequence=sequence, operation=operation, payload=payload, handlers=handlers)['value']

    def pending_delegation_event(self, *, execution_id, session_id, delegation_id):
        def read(state):
            row = find(state, delegation_id)
            if (row is None or row['parent_session_id'] != session_id or row['owner_execution_id'] != execution_id
                    or row['state'] == 'running' or row['delivery_state'] != 'pending' or row['event_json'] is None):
                return None
            return json.loads(row['event_json'])
        return self._transaction.run(read, write=False)
