"""Hosted owner/member facts joined to the original authority clock, not copies."""
from __future__ import annotations

import json
from typing import Any

from ...authority.vocabulary import OwnerRule
from ...core.errors import AuthorityRefusal
from ...gateway.hosted_rooms import HostedMemberGuard, HostedTaskIdentity, TaskConflictError, DriverValidationError
from session_rules.hosted_rooms import IDENTIFIER_RE
from session_rules.hosted_tasks import normalize_task_payload
from session_rules.legacy_local import same_owner

from .hosted_graph import HostedSnapshot
from .hosted_rows import find
from .worker_state import _require_positive_epoch, epoch

OWNER_PREFIX = 'gateway.hosted.owner.v1:'
TRANSPORT_PREFIX = 'gateway.hosted.transport.v1:'
MEMBER_HOMES_PREFIX = 'gateway.hosted.member_homes.v1:'
LIVE_ATTEMPT = frozenset({'running', 'stopping', 'deferred', 'indeterminate'})
STOPPING = frozenset({'stopping', 'deferred'})


def claim_owner(
    state: HostedSnapshot,
    value: int,
    room_id: str,
    actor: str,
    rule: OwnerRule | None,
    *,
    create: bool,
    check_authority_epoch: bool = True,
) -> None:
    if (not isinstance(actor, str) or not actor or not isinstance(room_id, str) or len(room_id) > 128
            or not IDENTIFIER_RE.fullmatch(room_id)):
        raise AuthorityRefusal('invalid_params')
    if check_authority_epoch:
        epoch(state, value, write=True)
    else:
        _require_positive_epoch(value)
    key = OWNER_PREFIX+room_id
    rows = state.authority['receipts']
    row = find(rows, key=key)
    if row is None and create:
        if (find(state.hosted['hosted_rooms'], room_id=room_id) is None
                and find(state.hosted['hosted_room_retired_ids'], room_id=room_id) is None):
            rows.append({'key': key, 'value': actor})
            return
    if row is None or not same_owner(row['value'], actor, rule):
        raise AuthorityRefusal('permission_denied')


def member_key(room_id: str, member_id: str) -> str:
    return MEMBER_HOMES_PREFIX+json.dumps([room_id, member_id], separators=(',', ':'))


def attempt_key(room_id: str, member_id: str, task_id: str, generation: int) -> str:
    return MEMBER_HOMES_PREFIX+json.dumps([room_id, member_id, task_id, int(generation)], separators=(',', ':'))


def attempt_homes(state: HostedSnapshot, room_id: str, member_id: str, statuses: frozenset[str] = LIVE_ATTEMPT) -> dict[str, tuple[str, bool]]:
    prefix = member_key(room_id, member_id)[:-1]+','
    found = {}
    for row in state.authority['receipts']:
        if row['key'].startswith(prefix):
            task_id, generation = json.loads(row['key'][len(MEMBER_HOMES_PREFIX):])[2:]
            task = find(state.hosted['hosted_room_driver_tasks'], room_id=room_id, task_id=task_id)
            found[row['key']] = (row['value'], task is not None and task['status'] in statuses and task['execution_generation'] == generation)
    return found


def member_authorized(state: HostedSnapshot, guard: HostedMemberGuard, *, operation: str) -> bool:
    owner = find(state.authority['receipts'], key=OWNER_PREFIX+guard.room_id)
    if owner is None or owner['value'] != guard.owner:
        return False
    room = find(state.hosted['hosted_rooms'], room_id=guard.room_id)
    if room is None or room['disbanded_at'] is not None:
        return False
    if (room['authority_gateway_id'], room['authority_epoch']) != (guard.gateway_id, guard.authority_epoch):
        return False
    members = json.loads(room['members_json'])
    if not any(m.get('member_id') == guard.member_id and m.get('profile') == guard.profile
               and (m.get('target') is None or (isinstance(m.get('target'), dict) and m['target'].get('kind', 'local') == 'local')) for m in members):
        return False
    if not guard.home_current:
        return False
    if guard.task is None:
        return True
    task = find(state.hosted['hosted_room_driver_tasks'], room_id=guard.room_id, task_id=guard.task.task_id)
    if task is None:
        return False
    try:
        payload, encoded, digest = normalize_task_payload(json.loads(task['payload_json']))
    except (TypeError, json.JSONDecodeError, DriverValidationError) as exc:
        raise TaskConflictError('stored task payload is invalid') from exc
    if (encoded, digest, payload['source_event_seq']) != (task['payload_json'], task['payload_digest'], task['source_event_seq']):
        raise TaskConflictError('stored task payload failed its integrity check')
    identity = HostedTaskIdentity(*(task[k] for k in ('room_id', 'task_id', 'thread_id', 'turn_id')))
    return (identity == guard.task and task['execution_generation'] == guard.generation
            and payload.get('target_profile') == guard.profile
            and payload.get('target_member_id', guard.profile) == guard.member_id
            and task['status'] in ({'running'} if operation in ('submit', 'execute') else {'running', 'stopping'}))


def freeze_authority(rows: dict[str, Any], room_id: str, gateway_id: str, epoch: int) -> None:
    # Original AFTER UPDATE trigger, applied within the SAME detached cut.
    for table in ('hosted_room_work_records_source', 'hosted_room_work_records_pending'):
        for row in rows[table]:
            if (row['room_id'] == room_id and row['disposition'] == 'current'
                    and (row['producer_gateway_id'], row['producer_epoch']) != (gateway_id, epoch)):
                row['disposition'] = ('superseded_authority' if table.endswith('_pending') and row['status'] != 'acked' else 'historical')
