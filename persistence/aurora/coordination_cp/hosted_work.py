"""Pure hosted evidence capture, preserving the original nested savepoint boundary.

Facts and evidence share one hosted CAS. Expected evidence failures restore only
that evidence cut; invalid current evidence stays classified in place. No SQL,
external writes, executable driver reconstruction or invented lineage.
"""
from __future__ import annotations

import copy
import json
import logging
from typing import Any

from ...gateway.hosted_rooms import AuthorityHistoryError, DriverStateError
from session_rules.hosted_rooms import (
    INVALID_TABLE, LIMITATIONS, MAX_AUTHORITY_SPANS, MAX_BYTES, MAX_RECEIPTS, MAX_STORE_BYTES, MAX_STORE_ROWS,
    MAX_TASKS, PENDING_TABLE, SOURCE_TABLE, _RECEIPT_FIELDS, _TASK_FIELDS, AuthoritySpan,
    InvalidStoredWorkRecord, WorkRecordCapacityError, WorkRecordError, WorkRecordPrefixError, _gateway,
    _validate_roster, at_sequence, digest, encode, retained_fields, roster_digest, scope,
    validate, validate_history, validate_provenance, validate_stored,
)
from session_rules.hosted_tasks import normalize_task_payload

from .hosted_rows import find, put
from ...core.errors import PermanentStoreError

logger = logging.getLogger('gateway.hosted_room_work_records')
TRANSFER_KINDS = ('authority.claimed', 'authority.lost')
RECEIPT_KEY = ('room_id', 'home_install_id', 'authority_gateway_id', 'authority_epoch', 'member_id',
               'target_install_id', 'target_profile', 'task_id', 'execution_generation')


def read_history(rows: dict[str, Any], room_id: str, *, gateway_id: str, epoch: int) -> list[dict[str, Any]] | None:
    events = sorted((r for r in rows['hosted_room_events'] if r['room_id'] == room_id
                     and r['kind'] in TRANSFER_KINDS), key=lambda r: r['seq'])[:MAX_AUTHORITY_SPANS]
    if len(events) >= MAX_AUTHORITY_SPANS:
        raise AuthorityHistoryError('authority history exceeds its bound')
    if not events:
        if epoch == 1:
            return None
        raise AuthorityHistoryError('current authority has no committed lineage')
    first = json.loads(events[0]['payload_json'])
    if isinstance(first, dict) and first.get('previous_gateway_id') == 'legacy':
        return None
    if not isinstance(first, dict) or 'previous_gateway_id' not in first:
        raise AuthorityHistoryError('authority history has no previous owner')
    history = [AuthoritySpan(_gateway(first['previous_gateway_id']), 1, 0)]
    for event in events:
        actor, payload = json.loads(event['actor_json']), json.loads(event['payload_json'])
        if actor != {'kind': 'system', 'id': 'authority-control'} or not isinstance(payload, dict):
            raise AuthorityHistoryError('authority claim provenance is invalid')
        expected = history[-1].epoch + 1
        if (payload.get('previous_gateway_id') != history[-1].gateway_id
                or type(payload.get('authority_epoch')) is not int or payload['authority_epoch'] != expected
                or event['authority_epoch'] != expected):
            raise AuthorityHistoryError('authority claim does not extend its predecessor')
        history.append(AuthoritySpan(_gateway(payload.get('authority_gateway_id')), expected, int(event['seq'])))
    result = [span.as_mapping() for span in history]
    validate_history(result, gateway_id=gateway_id, epoch=epoch)
    return result


def source_prefix(rows: dict[str, Any], room_id: str, authority: dict[str, Any], seq: int) -> tuple[Any, str]:
    history = read_history(rows, room_id, gateway_id=authority['gateway_id'], epoch=authority['epoch'])
    if history is None:
        raise WorkRecordPrefixError('successor work evidence has no verified lineage')
    spans = validate_history(history, gateway_id=authority['gateway_id'], epoch=authority['epoch'])
    events = sorted((r for r in rows['hosted_room_events'] if r['room_id'] == room_id and r['seq'] <= seq),
                    key=lambda r: r['seq'])
    for count, event in enumerate(events, 1):
        span = at_sequence(spans, count)
        actor = json.loads(event['actor_json'])
        boundary = span.epoch > 1 and count == span.from_seq
        if (event['seq'] != count or event['authority_epoch'] != span.epoch
                or (actor.get('kind') == 'gateway' and actor.get('id') != span.gateway_id)
                or (event['kind'] in TRANSFER_KINDS) != boundary):
            raise WorkRecordPrefixError('work record history prefix is not verified')
    if len(events) != seq:
        raise WorkRecordPrefixError('work record history prefix is unavailable')
    return spans, digest(history)


def history_anchor(rows: dict[str, Any], table: str, room_id: str, seq: int) -> str:
    if seq == 0:
        return digest([])
    event = find(rows[table], room_id=room_id, seq=seq)
    if event is None:
        raise WorkRecordPrefixError('work record history prefix is unavailable')
    return digest([event['seq'], event['event_id'], event['kind'], json.loads(event['actor_json']),
                   event['authority_epoch'], json.loads(event['payload_json']), float(event['created_at'])])


def _row_size(table: str, row: dict[str, Any]) -> int:
    return 20 + sum(len(str(row[field]).encode('utf-8')) for field in retained_fields(table) if row[field] is not None)


def import_evidence(rows: dict[str, Any], table: str, row: dict[str, Any]) -> None:
    """Original BEFORE INSERT guards on a plain handoff INSERT, not upsert."""
    if table == INVALID_TABLE:
        raise PermanentStoreError('invalid work evidence is immutable')
    keys = ('room_id', 'producer_gateway_id', 'producer_epoch') + (('target_install_id',) if table == PENDING_TABLE else ())
    old = find(rows[table], **{key: row[key] for key in keys})
    if old is not None:
        raise PermanentStoreError('historical work record is immutable' if old['disposition'] != 'current' else 'work record key already exists')
    tables = (SOURCE_TABLE, PENDING_TABLE, INVALID_TABLE)
    total = sum(_row_size(label, value) for label in tables for value in rows[label])
    count = sum(len(rows[label]) for label in tables)
    if total + _row_size(table, row) > MAX_STORE_BYTES or count + 1 > MAX_STORE_ROWS:
        raise PermanentStoreError('work record storage is full')
    rows[table].append(copy.deepcopy(row))


def save(rows: dict[str, Any], table: str, record: dict[str, Any], *, target_install_id: str | None = None,
         route_generation: str | None = None) -> None:
    key: dict[str, Any] = dict(zip(('room_id', 'producer_gateway_id', 'producer_epoch'), scope(record)))
    value = dict(revision=record['revision'], digest=record['digest'], record_json=encode(record), disposition='current')
    if target_install_id is not None:
        key['target_install_id'] = target_install_id
        value.update(route_generation=route_generation, status='pending')
    old = find(rows[table], **key)
    if old is not None and old['disposition'] != 'current':
        raise WorkRecordError('historical work record is immutable')
    tables = (SOURCE_TABLE, PENDING_TABLE, INVALID_TABLE)
    total = sum(_row_size(t, row) for t in tables for row in rows[t])
    count = sum(len(rows[t]) for t in tables)
    if (total - (_row_size(table, old) if old else 0) + _row_size(table, {**key, **value}) > MAX_STORE_BYTES
            or count - bool(old) + 1 > MAX_STORE_ROWS):
        raise WorkRecordCapacityError('work record storage is full')
    put(rows[table], key, value)


def stored(row: dict[str, Any]) -> dict[str, Any]:
    try:
        return validate_stored(row)
    except InvalidStoredWorkRecord:
        if row['disposition'] == 'current':
            row['disposition'] = 'invalid'
        raise


def _capture_tasks(rows: dict[str, Any], room_id: str) -> tuple[list[Any], list[Any], str | None]:
    # All durable hosted tables are provisioned together; missing is a CP
    # readiness refusal, never the legacy optional-schema empty-store branch.
    published = {r['task_id'] for r in rows['hosted_room_policy_publications'] if r['room_id'] == room_id
                 and r['kind'] in ('turn.settled', 'turn.failed', 'turn.cancelled')}
    tasks = sorted((r for r in rows['hosted_room_driver_tasks'] if r['room_id'] == room_id
                    and (r['status'] not in ('settled', 'failed', 'cancelled') or r['task_id'] not in published)),
                   key=lambda r: r['task_id'])[:MAX_TASKS+1]
    receipts = [{k: r[k] for k in sorted(_RECEIPT_FIELDS)} for r in sorted(
        (r for r in rows['hosted_room_remote_runs'] if r['room_id'] == room_id and r['task_id'] not in published),
        # Original room-prefix PK scan supplies ties to the stable SQL sorter.
        key=lambda r: (r['task_id'], r['execution_generation'], r['member_id'],
                       *(r[k] for k in RECEIPT_KEY)))[:MAX_RECEIPTS+1]]
    if len(tasks) > MAX_TASKS or len(receipts) > MAX_RECEIPTS:
        return [], [], 'bounds_exceeded'
    result = []
    for row in tasks:
        try:
            payload, encoded, payload_digest = normalize_task_payload(json.loads(row['payload_json']))
        except (ValueError, DriverStateError):
            return [], [], 'unsupported_task'
        if (payload_digest != row['payload_digest'] or encoded != row['payload_json']
                or payload['source_event_seq'] != row['source_event_seq']):
            return [], [], 'unsupported_task'
        result.append({**{key: row[key] for key in _TASK_FIELDS - {'payload_sha256', 'phase', 'member_id', 'profile'}},
                       'payload_sha256': payload_digest, 'phase': row['status'], 'profile': payload['target_profile'],
                       'member_id': payload.get('target_member_id', payload['target_profile'])})
    return result, receipts, None


def _record(rows: dict[str, Any], room: dict[str, Any]) -> tuple[dict[str, Any], Any]:
    room_id, gateway = room['room_id'], room['authority_gateway_id']
    seq = room['next_seq']-1
    tasks, receipts, reason = _capture_tasks(rows, room_id)
    stops = [r for r in rows['hosted_room_events'] if r['room_id'] == room_id and r['kind'] == 'room.stop_requested']
    stop = max(stops, key=lambda r: r['seq']) if stops else None
    content = {
        'version': 1 if room['authority_epoch'] == 1 else 2, 'room_id': room_id, 'home_install_id': gateway,
        'authority': {'gateway_id': gateway, 'epoch': room['authority_epoch']},
        'roster_sha256': roster_digest(json.loads(room['members_json'])),
        'history': {'seq': seq, 'event_sha256': history_anchor(rows, 'hosted_room_events', room_id, seq)},
        'availability': 'unavailable' if reason else 'available', 'reason': reason,
        'tasks': tasks, 'receipts': receipts, 'limitations': LIMITATIONS,
        'stop': {'closing': False, 'revocation_complete': False, 'seq': stop['seq'] if stop else 0,
                 'cancel_id': json.loads(stop['payload_json']).get('cancel_id') if stop else None},
    }
    spans = None
    if content['version'] == 2:
        spans, content['lineage_sha256'] = source_prefix(rows, room_id, content['authority'], seq)
        content['incompleteness'] = ['prior_authority_work_unknown']
    return content, spans


def capture(rows: dict[str, Any], *, room_id: str, local_gateway_id: str, through_seq: int | None = None) -> dict[str, Any]:
    room = find(rows['hosted_rooms'], room_id=room_id)
    if room is None or room['authority_gateway_id'] != local_gateway_id or room['disbanded_at'] is not None:
        raise WorkRecordError('work record source is unavailable')
    if through_seq is not None and room['next_seq']-1 > through_seq:
        raise WorkRecordPrefixError('history delivery must precede work records')
    content, spans = _record(rows, room)
    key = dict(zip(('room_id', 'producer_gateway_id', 'producer_epoch'), scope(content)))
    previous = find(rows[SOURCE_TABLE], **key)
    previous_record = stored(previous) if previous is not None else None
    revision = previous_record['revision']+1 if previous_record else 1
    record = {**content, 'revision': revision, 'digest': digest(content)}
    if len(encode(record).encode('utf-8')) > MAX_BYTES:
        content.update(tasks=[], receipts=[], availability='unavailable', reason='bounds_exceeded')
        record = {**content, 'revision': revision, 'digest': digest(content)}
    try:
        validate(record)
        _validate_roster(record, json.loads(room['members_json']))
        if spans is not None:
            validate_provenance(record, spans)
    except WorkRecordError:
        if content['reason'] is not None:
            raise
        content.update(tasks=[], receipts=[], availability='unavailable', reason='unsupported_task')
        record = validate({**content, 'revision': revision, 'digest': digest(content)})
    if previous_record is not None and previous_record['digest'] == record['digest']:
        return previous_record
    save(rows, SOURCE_TABLE, record)
    return record


def capture_transition(rows: dict[str, Any], room_id: str) -> None:
    room = find(rows['hosted_rooms'], room_id=room_id)
    if room is None or room['disbanded_at'] is not None:
        return
    # Equivalent to the original nested SAVEPOINT: keep the caller's just-made
    # fact transition, restore only capture changes on an expected refusal.
    before = copy.deepcopy(rows)
    try:
        capture(rows, room_id=room_id, local_gateway_id=room['authority_gateway_id'])
    except InvalidStoredWorkRecord:
        logger.warning('Hosted work evidence invalid for room %s', room_id)
    except WorkRecordError:
        rows.clear()
        rows.update(before)
        logger.warning('Hosted work evidence unavailable for room %s', room_id, exc_info=True)
