"""Pure bounded policy projection transitions over the original hosted tables."""
from __future__ import annotations

import json
from collections.abc import Mapping
from typing import Any

from ...gateway.hosted_rooms import PolicyProjectionError, RoomNotFoundError
from session_rules.hosted_rooms import compact_json
from .hosted_events import event_view
from .hosted_rows import find, put

MAX_ACTIVE_POLICY_EVENTS = 64
MAX_ACTIVE_RETRY_RECEIPTS = 64
MAX_THREAD_TRANSCRIPT_EVENTS = 24
TRANSCRIPT_SCHEMA_VERSION = 5
TERMINAL_KINDS = frozenset({'turn.settled', 'turn.failed', 'turn.cancelled', 'turn.deferred'})
REOPENED_KINDS = (*sorted(TERMINAL_KINDS), 'message.member', 'room.assignment', 'room.routed', 'room.continued')
PREFIX = 'hosted_room_policy_'


def text(mapping: Mapping[str, Any], key: str) -> str:
    return str(mapping.get(key) or '')


def require_room(rows, room_id):
    if find(rows['hosted_rooms'], room_id=room_id) is None:
        raise RoomNotFoundError('hosted room not found')


def log(rows, room_id):
    return sorted((r for r in rows['hosted_room_events'] if r['room_id'] == room_id), key=lambda r: r['seq'])


def active_event(rows, event, thread_id, discussion_event_id):
    key = dict(room_id=event['room_id'], seq=int(event['seq']))
    if find(rows[PREFIX+'events'], **key) is None:
        rows[PREFIX+'events'].append(dict(**key, thread_id=thread_id, discussion_event_id=discussion_event_id,
                                         event_json=compact_json(dict(event))))


def transcript_event(rows, event, thread_id, settled_seq=None):
    key = dict(room_id=event['room_id'], thread_id=thread_id, seq=int(event['seq']))
    row = find(rows[PREFIX+'transcript'], **key)
    if row is None:
        rows[PREFIX+'transcript'].append(dict(**key, kind=str(event['kind']), settled_seq=settled_seq))
    elif settled_seq is not None:
        row['settled_seq'] = settled_seq
    if event['kind'] in {'message.user', 'message.member'}:
        recent = sorted((r['seq'] for r in rows[PREFIX+'transcript'] if r['room_id'] == event['room_id']
            and r['thread_id'] == thread_id and r['kind'] in {'message.user', 'message.member'}), reverse=True)
        if len(recent) >= MAX_THREAD_TRANSCRIPT_EVENTS:
            cutoff = recent[MAX_THREAD_TRANSCRIPT_EVENTS-1]
            rows[PREFIX+'transcript'][:] = [r for r in rows[PREFIX+'transcript'] if not (
                r['room_id'] == event['room_id'] and r['thread_id'] == thread_id and r['seq'] < cutoff)]


def discussion_events(rows, *, room_id, thread_id, discussion_event_id, bound_error, max_active_events):
    active = []
    candidates = [r for r in rows[PREFIX+'events'] if r['room_id'] == room_id and r['discussion_event_id'] == discussion_event_id]
    for receipts, bound in ((False, max_active_events), (True, MAX_ACTIVE_RETRY_RECEIPTS)):
        selected = [json.loads(r['event_json']) for r in sorted(candidates, key=lambda r: r['seq'])
                    if (json.loads(r['event_json']).get('kind') == 'turn.deferred') == receipts]
        if len(selected) > bound:
            raise PolicyProjectionError(bound_error)
        active.extend(selected)
    # UNION ALL intentionally retains duplicate seq references for the bound.
    refs = [r['seq'] for r in rows[PREFIX+'transcript'] if r['room_id'] == room_id and r['thread_id'] == thread_id]
    refs.extend(r['settled_seq'] for r in rows[PREFIX+'transcript'] if r['room_id'] == room_id
                and r['thread_id'] == thread_id and r['settled_seq'] is not None)
    events = {r['seq']: r for r in log(rows, room_id)}
    transcript = [event_view(events[seq]) for seq in sorted(refs) if seq in events]
    bound = min(2**63-2, MAX_THREAD_TRANSCRIPT_EVENTS*(max_active_events+MAX_ACTIVE_RETRY_RECEIPTS+2))
    if len(transcript) > bound:
        raise PolicyProjectionError('thread policy transcript exceeded its bound')
    by_seq = {int(event['seq']): event for event in (*transcript, *active)}
    source_ids = {text(e['payload'], 'discussion_event_id') for e in by_seq.values()
                  if e['kind'] == 'turn.settled' and not e['payload'].get('passed')}
    source_ids.difference_update(text(e, 'event_id') for e in by_seq.values())
    for row in events.values():
        if row['kind'] == 'message.user' and row['event_id'] in source_ids and json.loads(row['payload_json']).get('thread_id') == thread_id:
            by_seq[int(row['seq'])] = event_view(row)
    return [by_seq[seq] for seq in sorted(by_seq)]


def _apply_user(rows, event):
    room_id, seq = str(event['room_id']), int(event['seq'])
    payload = event.get('payload')
    payload = payload if isinstance(payload, Mapping) else {}
    thread_id = text(payload, 'thread_id')
    event_id = text(event, 'event_id')
    if not thread_id or not event_id:
        return
    put(rows[PREFIX + 'threads'], dict(room_id=room_id, thread_id=thread_id), dict(discussion_event_id=event_id, latest_user_seq=seq, completed=0))
    active_event(rows, event, thread_id, event_id)
    transcript_event(rows, event, thread_id)


def _apply_discussion(rows, event):
    room_id, seq, kind = (str(event['room_id']), int(event['seq']), text(event, 'kind'))
    payload = event.get('payload')
    payload = payload if isinstance(payload, Mapping) else {}
    thread_id, discussion = (text(payload, 'thread_id'), text(payload, 'discussion_event_id'))
    if any(r['room_id'] == room_id and r['discussion_event_id'] == discussion for r in rows[PREFIX + 'events']):
        active_event(rows, event, thread_id, discussion)
    if kind not in TERMINAL_KINDS:
        return
    task_id = text(payload, 'task_id')
    generation = int(payload.get('execution_generation') or 0) if kind == 'turn.deferred' else 0
    key = dict(room_id=room_id, task_id=task_id, kind=kind, execution_generation=generation)
    if task_id and find(rows[PREFIX + 'publications'], **key) is None:
        rows[PREFIX + 'publications'].append(dict(**key, seq=seq))
    member_id, seen = (text(payload, 'member_id'), int(payload.get('seen_through_seq') or 0))
    if kind == 'turn.settled' and payload.get('message_event_id'):
        committed = find(rows['hosted_room_events'], room_id=room_id, event_id=payload['message_event_id'])
        if committed is not None:
            committed = event_view(committed)
            if committed['kind'] == 'message.member' and text(committed['payload'], 'discussion_event_id') == discussion:
                seen = max(seen, int(committed['seq']))
                transcript_event(rows, committed, thread_id, settled_seq=seq)
    else:
        transcript_event(rows, event, thread_id)
    if member_id and seen > 0:
        key = dict(room_id=room_id, thread_id=thread_id, member_id=member_id)
        previous = find(rows[PREFIX + 'watermarks'], **key)
        put(rows[PREFIX + 'watermarks'], key, dict(seen_through_seq=max(seen, previous['seen_through_seq'] if previous else 0)))


def _apply_activity(rows, event):
    room_id = str(event['room_id'])
    payload = event.get('payload')
    payload = payload if isinstance(payload, Mapping) else {}
    thread_id, discussion = (text(payload, 'thread_id'), text(payload, 'discussion_event_id'))
    rows[PREFIX + 'events'][:] = [r for r in rows[PREFIX + 'events'] if not (r['room_id'] == room_id and r['discussion_event_id'] == discussion)]
    rows[PREFIX + 'threads'][:] = [r for r in rows[PREFIX + 'threads'] if not (r['room_id'] == room_id and r['thread_id'] == thread_id and (r['discussion_event_id'] == discussion))]


def _apply_continued(rows, event):
    room_id, seq = str(event['room_id']), int(event['seq'])
    payload = event.get('payload')
    payload = payload if isinstance(payload, Mapping) else {}
    discussion = text(payload, 'discussion_event_id')
    source = find(rows['hosted_room_events'], room_id=room_id, event_id=discussion)
    if source is None or source['kind'] != 'message.user':
        return
    source_event = event_view(source)
    thread_id = text(source_event['payload'], 'thread_id')
    if any(r['kind'] == 'message.user' and source['seq'] < r['seq'] <= seq and (json.loads(r['payload_json']).get('thread_id') == thread_id) for r in log(rows, room_id)):
        return
    put(rows[PREFIX + 'threads'], dict(room_id=room_id, thread_id=thread_id), dict(discussion_event_id=discussion, latest_user_seq=int(source['seq']), completed=0))
    active_event(rows, source_event, thread_id, discussion)
    for row in log(rows, room_id):
        if source['seq'] < row['seq'] <= seq and row['kind'] in REOPENED_KINDS and (json.loads(row['payload_json']).get('discussion_event_id') == discussion):
            active_event(rows, event_view(row), thread_id, discussion)


def _apply_stop(rows, event):
    room_id, seq = str(event['room_id']), int(event['seq'])
    cursor = find(rows[PREFIX + 'cursors'], room_id=room_id)
    if cursor is not None:
        cursor['stopped_through_seq'] = max(cursor['stopped_through_seq'], seq)


APPLY = {
    'message.user': _apply_user,
    **dict.fromkeys((*TERMINAL_KINDS, 'message.member', 'room.assignment', 'room.routed'), _apply_discussion),
    'room.activity': _apply_activity, 'room.continued': _apply_continued, 'room.stop_requested': _apply_stop,
}


def apply_event(rows, event):
    handler = APPLY.get(text(event, 'kind'))
    if handler is not None:
        handler(rows, event)



def ensure_cursor(rows, room_id):
    require_room(rows, room_id)
    cursor = find(rows[PREFIX+'cursors'], room_id=room_id)
    if cursor is None:
        cursor = put(rows[PREFIX+'cursors'], dict(room_id=room_id), dict(through_seq=0, stopped_through_seq=0, updated_at=0.0))
    state = find(rows[PREFIX+'transcript_state'], room_id=room_id)
    if state is None or int(state['schema_version']) < TRANSCRIPT_SCHEMA_VERSION:
        for label in ('events', 'threads', 'watermarks', 'transcript'):
            rows[PREFIX+label][:] = [r for r in rows[PREFIX+label] if r['room_id'] != room_id]
        cursor.update(through_seq=0, stopped_through_seq=0)
        put(rows[PREFIX+'transcript_state'], dict(room_id=room_id), dict(schema_version=TRANSCRIPT_SCHEMA_VERSION))
    return int(cursor['through_seq'])


def published_task_events(rows, *, room_id, task_id):
    if not task_id:
        return []
    digest = task_id.removeprefix('dtask:')
    events = [event_view(r) for r in log(rows, room_id) if r['event_id'] in (f'dmessage:{digest}', f'dterminal:{digest}')]
    if any(event['payload'].get('task_id') != task_id for event in events):
        raise PolicyProjectionError('published task receipt identity changed')
    return events
