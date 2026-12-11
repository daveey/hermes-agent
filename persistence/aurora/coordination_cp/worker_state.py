"""Pure worker assignment, epoch and receipt transitions on the original graph.

These reducers never issue HTTP, SQL, clock, identity, randomness or process
queries. Host observations and newly allocated IDs are explicit inputs. A
handler may mutate other domains in the same cut; publication remains one CAS.
"""
from __future__ import annotations

import hashlib
import hmac
import json
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any

from ...authority.vocabulary import admission_fingerprint
from ...core.canonical import canonical_json
from ...core.errors import AuthorityRefusal, FenceStale, StaleFenceKind
from ...core.fences import AuthorityEpoch, ExecutionGeneration
from ...core.identity import SessionId
from ...workers.executions import WorkerExecutionId, WorkerExecutionRecord, WorkerKind, WorkerStatus
from ...workers.vocabulary import CHILD_SEPARATOR, RECEIPT_PAYLOAD_MAX_BYTES
from .transaction import GraphSnapshot


@dataclass(frozen=True)
class Assignment:
    epoch: AuthorityEpoch
    execution_id: WorkerExecutionId
    session_id: SessionId
    generation: ExecutionGeneration


@dataclass(frozen=True)
class Receipt:
    assignment: Assignment
    sequence: int
    operation: str
    payload: Any
    digest: str

    @classmethod
    def prepare(cls, assignment: Assignment, sequence: int, operation: str, payload: Any) -> Receipt:
        if type(sequence) is not int or sequence < 1 or not isinstance(operation, str):
            raise AuthorityRefusal('invalid_params')
        try:
            encoded = canonical_json(payload)
        except (TypeError, ValueError) as exc:
            raise AuthorityRefusal('invalid_params') from exc
        if len(encoded.encode('utf-8', errors='surrogatepass')) > RECEIPT_PAYLOAD_MAX_BYTES:
            raise AuthorityRefusal('invalid_params')
        decoded = json.loads(encoded)
        digest = admission_fingerprint(canonical_target=str(assignment.session_id),
                                       payload={'operation': operation, 'payload': decoded})
        return cls(assignment, sequence, operation, decoded, digest)


def _require_positive_epoch(value: int) -> None:
    if type(value) is not int or value < 1:
        raise FenceStale(StaleFenceKind.STALE_EPOCH, 'runtime_epoch', 'singleton')


def epoch(state: GraphSnapshot, value: int, *, write: bool) -> None:
    _require_positive_epoch(value)
    rows = state.authority['epochs']
    current = rows[0] if rows else None
    if current is not None and value < current['epoch']:
        raise FenceStale(StaleFenceKind.STALE_EPOCH, 'runtime_epoch', 'singleton')
    if write and (current is None or value > current['epoch']):
        if current is None:
            rows.append({'singleton': 1, 'epoch': value, 'instance_id': 'aurora-local'})
        else:
            current['epoch'] = value


def assignment_row(state: GraphSnapshot, assignment: Assignment) -> dict[str, Any]:
    row = next((r for r in state.workers['executions'] if r['execution_id'] == str(assignment.execution_id)), None)
    if row is None:
        raise AuthorityRefusal('not_found')
    if row['session_id'] != str(assignment.session_id):
        raise AuthorityRefusal('permission_denied')
    if type(assignment.generation) is not int or row['generation'] != assignment.generation:
        raise AuthorityRefusal('stale_generation')
    return row


def record(row: Mapping[str, Any]) -> WorkerExecutionRecord:
    return WorkerExecutionRecord(
        execution_id=WorkerExecutionId(row['execution_id']), session_id=SessionId(row['session_id']),
        kind=WorkerKind(row['kind']), owner_epoch=AuthorityEpoch(row['owner_epoch']),
        generation=ExecutionGeneration(row['generation']), status=WorkerStatus(row['status']),
        last_sequence=row['last_sequence'],
    )


def secret_digest(secret: str) -> str:
    if not isinstance(secret, str) or not secret or len(secret) > 1024:
        raise AuthorityRefusal('invalid_params')
    return hashlib.sha256(secret.encode('utf-8')).hexdigest()


def register(
    state: GraphSnapshot,
    assignment: Assignment,
    kind: WorkerKind,
    digest: str,
    *,
    check_authority_epoch: bool = True,
) -> WorkerExecutionRecord:
    if check_authority_epoch:
        epoch(state, assignment.epoch, write=True)
    else:
        _require_positive_epoch(assignment.epoch)
    if type(assignment.generation) is not int or assignment.generation < 0:
        raise AuthorityRefusal('stale_generation')
    eid, sid = str(assignment.execution_id), str(assignment.session_id)
    for row in state.workers['executions']:
        if row['execution_id'] == eid:
            if (row['session_id'], row['generation'], row['kind'], row['owner_epoch'], row['adoption_digest']) != (
                sid, assignment.generation, kind.value, assignment.epoch, digest,
            ):
                raise AuthorityRefusal('admission_conflict')
            return record(row)
    if any(row['session_id'] == sid and row['status'] != 'terminal' for row in state.workers['executions']):
        raise AuthorityRefusal('stale_generation')
    row = {'execution_id': eid, 'session_id': sid, 'kind': kind.value, 'owner_epoch': assignment.epoch,
           'generation': assignment.generation, 'status': 'registered', 'adoption_digest': digest, 'last_sequence': 0}
    state.workers['executions'].append(row)
    return record(row)


def adopt(
    state: GraphSnapshot,
    assignment: Assignment,
    digest: str,
    *,
    check_authority_epoch: bool = True,
) -> WorkerExecutionRecord:
    if check_authority_epoch:
        epoch(state, assignment.epoch, write=True)
    else:
        _require_positive_epoch(assignment.epoch)
    row = assignment_row(state, assignment)
    if row['status'] == 'terminal':
        raise AuthorityRefusal('stale_generation')
    if not hmac.compare_digest(row['adoption_digest'], digest):
        raise AuthorityRefusal('permission_denied')
    if str(assignment.execution_id).startswith('admission-worker:') and row['owner_epoch'] != assignment.epoch:
        raise AuthorityRefusal('stale_epoch')
    row.update(owner_epoch=assignment.epoch, status='running')
    return record(row)


def verify(state: GraphSnapshot, assignment: Assignment, digest: str) -> WorkerExecutionRecord:
    row = assignment_row(state, assignment)
    if not hmac.compare_digest(row['adoption_digest'], digest):
        raise AuthorityRefusal('permission_denied')
    return record(row)


def compact_receipts(state: GraphSnapshot, execution_id: str) -> None:
    for receipt in state.workers['receipts']:
        if receipt['execution_id'] != execution_id:
            continue
        try:
            decoded = json.loads(receipt['result_json'])
        except (ValueError, TypeError):
            continue
        if isinstance(decoded, dict) and ('messages' in decoded or 'session' in decoded):
            receipt['result_json'] = json.dumps({'retired': True})


def retire_descendants(state: GraphSnapshot, execution_id: str) -> None:
    low = execution_id + CHILD_SEPARATOR
    high = execution_id + CHILD_SEPARATOR[:-1] + ';'
    for row in state.workers['executions']:
        if low <= row['execution_id'] < high and row['status'] != 'terminal':
            row['status'] = 'terminal'
            compact_receipts(state, row['execution_id'])


def apply_receipt(
    state: GraphSnapshot, receipt: Receipt,
    handler: Callable[[GraphSnapshot, str, Any], dict[str, Any]],
    *,
    check_authority_epoch: bool = True,
) -> dict[str, Any]:
    target = receipt.assignment
    if check_authority_epoch:
        epoch(state, target.epoch, write=True)
    else:
        _require_positive_epoch(target.epoch)
    row = assignment_row(state, target)
    if row['owner_epoch'] != target.epoch:
        raise AuthorityRefusal('stale_epoch')
    for old in state.workers['receipts']:
        if old['execution_id'] == str(target.execution_id) and old['sequence'] == receipt.sequence:
            if old['payload_digest'] != receipt.digest:
                raise AuthorityRefusal('admission_conflict')
            if json.loads(old['result_json']) == {'retired': True}:
                raise AuthorityRefusal('stale_generation')
            return json.loads(old['result_json'])
    if row['status'] not in ('registered', 'running'):
        raise AuthorityRefusal('stale_generation')
    if receipt.sequence != row['last_sequence'] + 1:
        raise AuthorityRefusal('invalid_params')
    result = handler(state, str(target.session_id), receipt.payload)
    state.workers['receipts'].append({
        'execution_id': str(target.execution_id), 'sequence': receipt.sequence, 'payload_digest': receipt.digest,
        'result_json': json.dumps(result, ensure_ascii=True, allow_nan=False),
    })
    row['last_sequence'] = receipt.sequence
    row['status'] = 'terminal' if receipt.operation == 'execution.finish' else 'running'
    if receipt.operation == 'execution.finish':
        compact_receipts(state, str(target.execution_id))
        retire_descendants(state, str(target.execution_id))
    return result
