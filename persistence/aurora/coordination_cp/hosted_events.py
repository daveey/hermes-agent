"""Pure hosted event/retention reducers; fixed row names, no SQL callbacks."""
from __future__ import annotations

import json
from typing import Any

from ...gateway.hosted_rooms import (
    AttachmentError, AuthorityConflictError, EventAttachmentConflictError, EventConflictError,
    EventCursorConflictError, HostedRoomError, RoomNotFoundError,
)
from session_rules.hosted_rooms import (
    CONTROL_EVENT_BYTE_RESERVE, CONTROL_EVENT_COUNT_RESERVE, DISBANDED_ROOM_RETENTION_SECONDS,
    MAX_DISBANDED_ROOM_TOMBSTONES, MAX_EVENTS_PER_ROOM, MAX_GATEWAY_EVENT_BYTES,
    MAX_LOG_PAGE_BYTES, MAX_ROOM_EVENT_BYTES, _CONTROL_EVENT_KINDS, utf8_len,
)
from session_rules.hosted_attachments import validate_manifest

from .hosted_rows import find, limit as row_limit, room

DEPENDENT = (
    'hosted_room_policy_transcript_state', 'hosted_room_policy_transcript', 'hosted_room_policy_publications',
    'hosted_room_policy_watermarks', 'hosted_room_policy_events', 'hosted_room_policy_threads',
    'hosted_room_policy_cursors', 'hosted_room_driver_tasks', 'hosted_room_driver_leases', 'hosted_room_remote_runs',
    'hosted_room_links', 'hosted_room_peer_reservations', 'hosted_room_events',
    'hosted_room_work_records_source', 'hosted_room_work_records_pending',
)


def room_view(row: dict[str, Any], *, idempotent: bool = False) -> dict[str, Any]:
    return dict(room_id=row['room_id'], name=row['name'], members=json.loads(row['members_json']),
                authority_gateway_id=row['authority_gateway_id'], authority_epoch=int(row['authority_epoch']),
                revision=int(row['revision']), created_at=float(row['created_at']), updated_at=float(row['updated_at']),
                idempotent=idempotent, **({'disbanded_at': float(row['disbanded_at'])} if row.get('disbanded_at') is not None else {}),
                **({'latest_seq': int(row['next_seq'])-1} if 'next_seq' in row else {}))


def event_view(row: dict[str, Any], *, idempotent: bool = False) -> dict[str, Any]:
    return dict(room_id=row['room_id'], seq=int(row['seq']), event_id=row['event_id'], kind=row['kind'],
                actor=json.loads(row['actor_json']), authority_epoch=int(row['authority_epoch']) if row['authority_epoch'] is not None else None,
                payload=json.loads(row['payload_json']), created_at=float(row['created_at']), idempotent=idempotent)


def active(rows: dict[str, Any], room_id: str, *, include_disbanded: bool = False) -> dict[str, Any]:
    result = room(rows, room_id)
    if result['disbanded_at'] is not None and not include_disbanded:
        raise RoomNotFoundError('hosted room not found')
    return result


def authority(row: dict[str, Any], gateway_id: str, epoch: int) -> None:
    if row['authority_gateway_id'] != gateway_id or row['authority_epoch'] != epoch:
        raise AuthorityConflictError('stale hosted room authority')


def retire(rows: dict[str, Any], room_id: str, now: float) -> None:
    if find(rows['hosted_room_retired_ids'], room_id=room_id) is None:
        rows['hosted_room_retired_ids'].append({'room_id': room_id, 'retired_at': now})


def prune(rows: dict[str, Any], *, now: float | None, max_gateway_event_bytes: int | None = None) -> int:
    disbanded = [r for r in rows['hosted_rooms'] if r['disbanded_at'] is not None]
    candidates = {r['room_id'] for r in disbanded if now is not None and r['disbanded_at'] <= now-DISBANDED_ROOM_RETENTION_SECONDS}
    newest = sorted(disbanded, key=lambda r: (-r['disbanded_at'], r['room_id']))
    candidates.update(r['room_id'] for r in newest[MAX_DISBANDED_ROOM_TOMBSTONES:])
    retained = sum(r['event_bytes'] for r in rows['hosted_rooms'])
    if max_gateway_event_bytes is not None and retained > max_gateway_event_bytes:
        for row in sorted(disbanded, key=lambda r: (r['disbanded_at'], r['room_id'])):
            candidates.add(row['room_id'])
            retained -= row['event_bytes']
            if retained <= max_gateway_event_bytes:
                break
    for row in disbanded:
        if row['room_id'] in candidates:
            retire(rows, row['room_id'], row['disbanded_at'])
    for label in (*DEPENDENT, 'hosted_rooms'):
        rows[label][:] = [r for r in rows[label] if r['room_id'] not in candidates]
    return len(candidates)


def prepare_event(rows: dict[str, Any], current: dict[str, Any], event_id: str, kind: str, actor_json: str,
                  payload_json: str, *, allow_control: bool = False) -> int:
    size = utf8_len(event_id, kind, actor_json, payload_json)
    count_reserve, byte_reserve = (CONTROL_EVENT_COUNT_RESERVE, CONTROL_EVENT_BYTE_RESERVE) if allow_control else (0, 0)
    if current['next_seq']-1 >= MAX_EVENTS_PER_ROOM + count_reserve:
        raise HostedRoomError('This Group Chat reached its history limit. Start a new Group Chat to continue.')
    if current['event_bytes']+size > MAX_ROOM_EVENT_BYTES + byte_reserve:
        raise HostedRoomError('This Group Chat reached its storage limit. Start a new Group Chat to continue.')
    total = sum(r['event_bytes'] for r in rows['hosted_rooms'])
    bound = MAX_GATEWAY_EVENT_BYTES + byte_reserve
    if total+size > bound:
        prune(rows, now=None, max_gateway_event_bytes=max(0, bound-size))
        total = sum(r['event_bytes'] for r in rows['hosted_rooms'])
    if total+size > bound:
        raise HostedRoomError('Group Chat storage is full on this host. Delete an old Group Chat and try again.')
    return size


def retain_attachments(rows: dict[str, Any], *, room_id: str, event_id: str, manifest: Any, now: float) -> None:
    normalized = validate_manifest(manifest)
    if not normalized:
        return
    if normalized != manifest:
        raise AttachmentError('published attachment metadata must be canonical')
    for entry in normalized:
        row = find(rows['hosted_room_attachments'], attachment_id=entry['attachment_id'])
        if (row is None or row['room_id'] != room_id or row['event_id'] != event_id or row['state'] != 'committed'
                or row['viewer_access'] != 1 or (row['expires_at'] is not None and row['expires_at'] <= now)
                or any(row[k] != v for k, v in entry.items())):
            raise EventAttachmentConflictError('attachment commitment changed before event publication')
    for entry in normalized:
        row = find(rows['hosted_room_attachments'], attachment_id=entry['attachment_id'])
        assert row is not None
        row.update(expires_at=None, updated_at=now)


def insert_event(rows: dict[str, Any], current: dict[str, Any], event_id: str, kind: str, actor_json: str,
                 epoch: int, payload_json: str, now: float, *, allow_control: bool = False) -> tuple[dict[str, Any], int]:
    size = prepare_event(rows, current, event_id, kind, actor_json, payload_json, allow_control=allow_control)
    event = dict(room_id=current['room_id'], seq=current['next_seq'], event_id=event_id, kind=kind,
                 actor_json=actor_json, authority_epoch=epoch, payload_json=payload_json, created_at=now)
    rows['hosted_room_events'].append(event)
    return event, size


def append(rows: dict[str, Any], *, room_id: str, event_id: str, kind: str, actor: dict[str, Any], actor_json: str,
           payload_json: str, authority_gateway_id: str, authority_epoch: int, expected_latest_seq: int | None,
           control_reserve: bool, now: float) -> dict[str, Any]:
    existing = find(rows['hosted_room_events'], room_id=room_id, event_id=event_id)
    if existing is not None:
        if tuple(existing[k] for k in ('kind', 'actor_json', 'authority_epoch', 'payload_json')) != (kind, actor_json, authority_epoch, payload_json):
            raise EventConflictError('event_id already exists with different content')
        return event_view(existing, idempotent=True)
    current = active(rows, room_id)
    authority(current, authority_gateway_id, authority_epoch)
    if expected_latest_seq is not None and current['next_seq']-1 != expected_latest_seq:
        raise EventCursorConflictError('room changed before event publication')
    if kind in ('message.user', 'message.member'):
        retain_attachments(rows, room_id=room_id, event_id=event_id, manifest=json.loads(payload_json).get('attachments', []), now=now)
    event, size = insert_event(rows, current, event_id, kind, actor_json, authority_epoch, payload_json, now,
                               allow_control=kind in _CONTROL_EVENT_KINDS or (control_reserve and actor['kind'] == 'gateway'))
    current.update(next_seq=current['next_seq']+1, event_bytes=current['event_bytes']+size, updated_at=now)
    return {**event_view(event), 'actor': actor}


def latest_payload(rows: dict[str, Any], room_id: str, kind: str, before_seq: int | None) -> Any:
    events = [r for r in rows['hosted_room_events'] if r['room_id'] == room_id and r['kind'] == kind
              and (before_seq is None or r['seq'] < int(before_seq))]
    return json.loads(max(events, key=lambda r: r['seq'])['payload_json']) if events else None


def read_page(rows: dict[str, Any], *, room_id: str, since_seq: int, limit: int, include_disbanded: bool = False) -> dict[str, Any]:
    current = active(rows, room_id, include_disbanded=include_disbanded)
    latest = current['next_seq']-1
    if since_seq > latest:
        raise HostedRoomError('since_seq is ahead of the hosted room log')
    selected = row_limit(sorted((r for r in rows['hosted_room_events'] if r['room_id'] == room_id and r['seq'] > since_seq),
                               key=lambda r: r['seq']), limit)
    events, cumulative = [], 0
    for event in selected:
        cumulative += utf8_len(*(event[k] for k in ('event_id', 'kind', 'actor_json', 'payload_json')))
        if cumulative <= MAX_LOG_PAGE_BYTES:
            events.append(event_view(event))
    def build(page):
        cursor = page[-1]['seq'] if page else since_seq
        return dict(events=page, cursor=cursor, latest_seq=latest, has_more=cursor < latest,
                    authority={'gateway_id': current['authority_gateway_id'], 'epoch': current['authority_epoch']})
    def fits(page):
        return utf8_len(json.dumps(build(page), ensure_ascii=False, separators=(',', ':'))) <= MAX_LOG_PAGE_BYTES
    if events and not fits(events):
        low, high = 1, len(events)
        while low < high:
            middle = (low+high+1)//2
            low, high = (middle, high) if fits(events[:middle]) else (low, middle-1)
        events = events[:low]
        if not fits(events):
            raise HostedRoomError('hosted room event exceeds replay page limit')
    return build(events)
