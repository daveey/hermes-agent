"""Hosted policy checkpoint with the original cursor/page transaction boundaries.

Each projection page is one placement CAS, not separate row HTTP writes. All
reducers are side effect free; only proven revision conflicts re-evaluate them.
"""
from __future__ import annotations

import threading
from collections.abc import Mapping
from typing import Any

from ...core.identity import JsonValue
from ...gateway.hosted_rooms import HostedPlacement, PolicyProjectionError, PolicySnapshot, RoomNotFoundError
from session_rules.hosted_rooms import MAX_LOG_LIMIT
from session_rules.hosted_tasks import validate_task_input
from .hosted_graph import HostedPlacementTransaction
from .hosted_events import event_view, read_page
from .hosted_rows import find, put
from . import hosted_policy_rows as policy

MAX_ACTIVE_POLICY_EVENTS = policy.MAX_ACTIVE_POLICY_EVENTS


class CPHostedRoomPolicy:
    def __init__(self, profile: HostedPlacementTransaction, shared: HostedPlacementTransaction) -> None:
        self._placements = {'profile': profile, 'shared': shared}
        self._prepared: dict[str, int] = {}
        self._prepare_lock = threading.RLock()

    def _run(self, placement: HostedPlacement, reducer: Any, *, write: bool) -> Any:
        if placement not in self._placements:
            raise ValueError('unknown hosted placement')
        return self._placements[placement].run(lambda state: reducer(state.hosted), write=write)

    def _prepare(self, placement: HostedPlacement, max_active_events: int) -> int:
        if isinstance(max_active_events, bool) or not isinstance(max_active_events, int) or max_active_events < 1:
            raise ValueError('max_active_events must be a positive integer')
        budget = min(2**63-2, max(MAX_ACTIVE_POLICY_EVENTS, max_active_events))
        with self._prepare_lock:
            capacity = self._prepared.get(placement)
            if capacity is None or capacity < budget:
                def reduce(rows):
                    row = find(rows[policy.PREFIX+'capacity'], singleton=1)
                    value = max(budget, int(row['max_active_events']) if row else budget)
                    put(rows[policy.PREFIX+'capacity'], dict(singleton=1), dict(max_active_events=value))
                    return value
                capacity = self._run(placement, reduce, write=True)
                self._prepared[placement] = capacity
            return capacity

    def _sync(self, placement: HostedPlacement, *, room_id: str, latest_seq: int) -> int:
        cursor = self._run(placement, lambda rows: policy.ensure_cursor(rows, room_id), write=True)
        if cursor > latest_seq:
            def bound(rows):
                policy.require_room(rows, room_id)
                if cursor >= int(find(rows['hosted_rooms'], room_id=room_id)['next_seq']):
                    raise PolicyProjectionError('room policy cursor is ahead of the durable log')
            self._run(placement, bound, write=False)
        while cursor < latest_seq:
            page = self._run(placement, lambda rows: read_page(rows, room_id=room_id, since_seq=cursor, limit=MAX_LOG_LIMIT), write=False)
            events = [e for e in page.get('events', []) if isinstance(e, Mapping)]
            next_cursor = int(page.get('cursor') or cursor)
            if not events or next_cursor <= cursor:
                raise PolicyProjectionError('hosted room policy cursor did not advance')
            def apply(rows):
                policy.require_room(rows, room_id)
                current = find(rows[policy.PREFIX+'cursors'], room_id=room_id)
                if current is None:
                    raise PolicyProjectionError('room policy cursor disappeared during replay')
                if int(current['through_seq']) != cursor:
                    return int(current['through_seq'])
                for event in events:
                    policy.apply_event(rows, event)
                current.update(through_seq=next_cursor, updated_at=float(events[-1].get('created_at') or 0))
                return None
            moved = self._run(placement, apply, write=True)
            cursor = next_cursor if moved is None else moved
        return cursor

    def snapshot(self, *, placement: HostedPlacement, room_id: str, latest_seq: int,
                 max_active_events: int = MAX_ACTIVE_POLICY_EVENTS) -> PolicySnapshot:
        capacity = self._prepare(placement, max_active_events)
        self._sync(placement, room_id=room_id, latest_seq=latest_seq)
        def reduce(rows):
            cursor = find(rows[policy.PREFIX+'cursors'], room_id=room_id)
            if cursor is None:
                raise RoomNotFoundError('hosted room checkpoint not found')
            through, stopped = int(cursor['through_seq']), int(cursor['stopped_through_seq'])
            threads = sorted((r for r in rows[policy.PREFIX+'threads'] if r['room_id'] == room_id
                and r['completed'] == 0 and r['latest_user_seq'] > stopped), key=lambda r: (r['latest_user_seq'], r['thread_id']))
            if not threads:
                return PolicySnapshot(through_seq=through, stopped_through_seq=stopped, events=(), watermarks={})
            thread = threads[0]
            thread_id = str(thread['thread_id'])
            events = policy.discussion_events(rows, room_id=room_id, thread_id=thread_id,
                discussion_event_id=str(thread['discussion_event_id']),
                bound_error='active room policy projection exceeded its bound', max_active_events=max(capacity, int(rows[policy.PREFIX+'capacity'][0]['max_active_events'])))
            watermarks = {(thread_id, str(r['member_id'])): int(r['seen_through_seq']) for r in rows[policy.PREFIX+'watermarks']
                          if r['room_id'] == room_id and r['thread_id'] == thread_id}
            return PolicySnapshot(through_seq=through, stopped_through_seq=stopped, events=tuple(events), watermarks=watermarks)
        return self._run(placement, reduce, write=False)

    def publication_exists(self, *, placement: HostedPlacement, room_id: str, task_id: str, status: str,
                           execution_generation: int, max_active_events: int = MAX_ACTIVE_POLICY_EVENTS) -> bool:
        self._prepare(placement, max_active_events)
        def reduce(rows):
            return any(r['room_id'] == room_id and r['task_id'] == task_id and
                ((r['kind'] == f'turn.{status}' and r['execution_generation'] == execution_generation) if status == 'deferred'
                 else r['kind'] in ('turn.settled', 'turn.failed', 'turn.cancelled')) for r in rows[policy.PREFIX+'publications'])
        return self._run(placement, reduce, write=False)

    def events_for_task(self, *, placement: HostedPlacement, room_id: str, source_event_seq: int,
                        input_context: Mapping[str, JsonValue] | None = None, task_id: str | None = None,
                        max_active_events: int = MAX_ACTIVE_POLICY_EVENTS) -> tuple[Mapping[str, JsonValue], ...]:
        capacity = self._prepare(placement, max_active_events)
        def reduce(rows):
            published = policy.published_task_events(rows, room_id=room_id, task_id=task_id)
            if input_context is not None:
                context = validate_task_input(input_context)
                seqs = sorted({source_event_seq, *context['event_seqs']})
                selected = [r for r in policy.log(rows, room_id) if r['seq'] in seqs]
                if len(selected) != len(seqs):
                    raise PolicyProjectionError('admitted task input event is missing')
                events = {int(r['seq']): event_view(r) for r in selected}
                source = events[source_event_seq]
                thread_id = policy.text(source['payload'], 'thread_id')
                if source['kind'] != 'message.user' or not thread_id:
                    raise PolicyProjectionError('admitted task source is not a user discussion')
                users = [r for r in policy.log(rows, room_id) if r['kind'] == 'message.user'
                         and event_view(r)['payload'].get('thread_id') == thread_id]
                if users:
                    events[int(users[-1]['seq'])] = event_view(users[-1])
                for event in published:
                    events[int(event['seq'])] = event
                return tuple(events[seq] for seq in sorted(events))
            row = find(rows['hosted_room_events'], room_id=room_id, seq=source_event_seq)
            if row is None or row['kind'] != 'message.user':
                return tuple(published)
            source = event_view(row)
            events = policy.discussion_events(rows, room_id=room_id, thread_id=policy.text(source['payload'], 'thread_id'),
                discussion_event_id=str(source['event_id']), bound_error='task policy projection exceeded its bound', max_active_events=max(capacity, int(rows[policy.PREFIX+'capacity'][0]['max_active_events'])))
            by_seq = {event['seq']: event for event in (*events, *published)}
            by_seq[source_event_seq] = source
            return tuple(by_seq[seq] for seq in sorted(by_seq))
        return self._run(placement, reduce, write=False)

    def compact_completed(self, *, placement: HostedPlacement, room_id: str,
                          max_active_events: int = MAX_ACTIVE_POLICY_EVENTS) -> None:
        self._prepare(placement, max_active_events)
        def reduce(rows):
            discussions = {str(r['discussion_event_id']) for r in rows[policy.PREFIX+'threads'] if r['room_id'] == room_id and r['completed'] == 1}
            rows[policy.PREFIX+'events'][:] = [r for r in rows[policy.PREFIX+'events'] if not (r['room_id'] == room_id and r['discussion_event_id'] in discussions)]
            rows[policy.PREFIX+'threads'][:] = [r for r in rows[policy.PREFIX+'threads'] if not (r['room_id'] == room_id and r['completed'] == 1)]
        self._run(placement, reduce, write=True)
