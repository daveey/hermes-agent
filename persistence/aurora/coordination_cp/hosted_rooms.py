"""Hosted rooms public contract on pure typed CP cuts, explicit injection only.

Profile owner, epoch, member homes and hosted facts share the original eight
clocks. Shared placement stays on its independent physical-root clock; handoff
imports fence that immutable source in the same destination transaction.
"""
from __future__ import annotations

import copy
import json
import time
from collections.abc import Collection, Mapping, Sequence
from typing import Any

from ...authority.vocabulary import OwnerRule
from ...conversation.sessions import TitleConflict, sanitize_title
from ...core.errors import AuthorityRefusal
from ...core.identity import JsonValue, SessionId
from ...gateway.hosted_rooms import (
    EventConflictError, HostedMemberGuard, HostedOwnerClaim, HostedPlacement, HostedRoomError,
    HostedRoomRefusal, RoomConflictError, RoomHeldGrantsPendingError, RoomNotFoundError,
)
from session_rules.hosted_rooms import (
    CONTEXT_EVENT_KIND, MAX_ACTIVE_ROOMS, MAX_GATEWAY_EVENT_BYTES, _CONTEXT_ACTOR, _EMPTY_CONTEXT,
    _actor_id, _actor_json, _claim_payload_json, _control_event, _legacy_members_match, _payload_json,
    _room_id, _system_actor_json, _validate_members, _validate_room_name, clock, context_from_payload,
    retry_fields, validate_context,
)

from .._base import Context
from . import hosted_authority as auth, hosted_events as events
from .hosted_graph import HostedGraphTransaction, HostedPlacementTransaction, HostedTransferTransaction
from .hosted_rows import find, limit as row_limit, put
from .transaction import fence_remote_epoch
from .worker_state import epoch as check_epoch
from .hosted_work import import_evidence

SESSION_CONFLICT = 'room session identity conflicts with existing data'
TITLE_CONFLICT = 'Another group already uses this room title on the target gateway. Rename or migrate that group before retrying.'


class CPHostedRooms:
    def __init__(
        self,
        profile: HostedGraphTransaction,
        shared: HostedPlacementTransaction,
        transfer: HostedTransferTransaction,
        *,
        remote_ctx: Context | None = None,
    ) -> None:
        if remote_ctx is not None and remote_ctx.coordination_owner is not None:
            raise ValueError('remote_ctx must use unowned AuroraTransport')
        self._profile, self._shared, self._transfer = profile, shared, transfer
        self._remote_ctx = remote_ctx

    def _run(self, placement: HostedPlacement, reducer: Any, *, write: bool) -> Any:
        if placement == 'profile':
            return self._profile.run(lambda state: reducer(state.hosted), write=write)
        if placement == 'shared':
            return self._shared.run(lambda state: reducer(state.hosted), write=write)
        raise ValueError('unknown hosted placement')

    def _run_profile_epoch(self, value: int, reducer: Any, *, write: bool) -> Any:
        def prepare(_state):
            remote_fenced = fence_remote_epoch(self._profile, self._remote_ctx, value, write=write)
            def wrapped(state):
                if not remote_fenced:
                    check_epoch(state, value, write=write)
                return reducer(state, remote_fenced)
            return wrapped
        return self._profile.run_prepared(prepare, write=write)

    def claim_owner(self, *, epoch: int, room_id: str, actor: str, owner: OwnerRule | None) -> None:
        self._prepare_epoch(epoch)
        self._run_profile_epoch(
            epoch,
            lambda state, remote_fenced: auth.claim_owner(
                state, epoch, room_id, actor, owner, create=False, check_authority_epoch=not remote_fenced,
            ),
            write=True,
        )

    def _prepare_epoch(self, value: int) -> None:
        # Existing Aurora commits this monotonic fence BEFORE its public
        # operation. A refused claim/create/import must not revive old callers.
        # An uncertain prefence outcome escapes; never proceed or replay it.
        if fence_remote_epoch(self._profile, self._remote_ctx, value, write=True):
            return
        self._profile.run(lambda state: check_epoch(state, value, write=True), write=True)

    def bind_transport(self, *, epoch: int, session_id: str, binding: str) -> None:
        self._prepare_epoch(epoch)
        key = auth.TRANSPORT_PREFIX+session_id
        def reduce(state, _remote_fenced):
            row = find(state.authority['receipts'], key=key)
            if row is not None and row['value'] != binding:
                raise AuthorityRefusal('permission_denied')
            if row is None:
                state.authority['receipts'].append({'key': key, 'value': binding})
        self._run_profile_epoch(epoch, reduce, write=True)

    def label_room_session(self, *, epoch: int, session_id: str, title: str) -> None:
        now = time.time()
        def reduce(state, _remote_fenced):
            rows = state.hosted['hosted_room_member_sessions']
            conflict = next((r for r in rows if r['title'] == title and r['session_id'] != session_id), None)
            if conflict is not None:
                raise TitleConflict(title, SessionId(conflict['session_id']))
            current = find(rows, session_id=session_id)
            if current is None:
                rows.append(dict(session_id=session_id, source='bot_room', title=title, hidden=1, started_at=now))
            else:
                current.update(title=title, hidden=1)
        self._run_profile_epoch(epoch, reduce, write=True)

    def ensure_room_member_session(self, *, session_id: str, title: str) -> str:
        now = time.time()
        def reduce(state):
            rows = state.hosted['hosted_room_member_sessions']
            row = find(rows, session_id=session_id)
            if row is not None:
                if row['title'] != title or row['source'] != 'bot_room':
                    raise HostedRoomRefusal(SESSION_CONFLICT)
                return session_id
            clean = sanitize_title(title)
            if any(r['title'] == clean and r['session_id'] != session_id for r in rows):
                raise HostedRoomRefusal(TITLE_CONFLICT)
            rows.append(dict(session_id=session_id, source='bot_room', title=clean, hidden=1, started_at=now))
            return session_id
        return self._profile.run(reduce, write=True)

    def record_member_home(self, *, room_id: str, member_id: str, home: str) -> None:
        key = auth.member_key(room_id, member_id)
        def reduce(state):
            rows = state.authority['receipts']
            row = find(rows, key=key)
            homes = json.loads(row['value']) if row is not None else []
            if home not in homes:
                # INSERT OR REPLACE moves this key to the end of row order.
                if row is not None:
                    rows.remove(row)
                rows.append({'key': key, 'value': json.dumps([*homes, home])})
        self._profile.run(reduce, write=True)

    def record_attempt_home(self, *, room_id: str, member_id: str, task_id: str, generation: int, home: str) -> None:
        key = auth.attempt_key(room_id, member_id, task_id, generation)
        def reduce(state):
            stale = {old for old, (_, live) in auth.attempt_homes(state, room_id, member_id).items() if not live and old != key}
            rows = state.authority['receipts']
            rows[:] = [r for r in rows if r['key'] not in stale]
            if find(rows, key=key) is None:
                rows.append({'key': key, 'value': home})
        self._profile.run(reduce, write=True)

    def create_room(self, *, placement: HostedPlacement, room_id: str, name: str, members: Sequence[Mapping[str, JsonValue]], authority_gateway_id: str, owner: HostedOwnerClaim | None = None, now: float | None = None) -> Mapping[str, JsonValue]:
        if owner is not None:
            if placement != 'profile':
                raise ValueError("an owner claim requires placement='profile'")
            self._prepare_epoch(owner.epoch)
        room_id, name = _room_id(room_id), _validate_room_name(name)
        normalized, members_json = _validate_members(members)
        gateway, timestamp = _actor_id(authority_gateway_id, 'authority_gateway_id'), clock(now)
        if owner is not None and placement != 'profile':
            raise ValueError("an owner claim requires placement='profile'")
        def reduce(rows):
            if find(rows['hosted_room_retired_ids'], room_id=room_id) is not None:
                raise RoomConflictError('room_id belongs to a disbanded room')
            existing = find(rows['hosted_rooms'], room_id=room_id)
            if existing is not None:
                if existing['disbanded_at'] is not None:
                    raise RoomConflictError('room_id belongs to a disbanded room')
                legacy = existing['authority_gateway_id'] == 'legacy' and gateway != 'legacy'
                if existing['name'] != name or not (existing['members_json'] == members_json or
                        (legacy and _legacy_members_match(existing['members_json'], normalized))):
                    raise RoomConflictError('room_id already exists with different state')
                if legacy:
                    return _adopt(rows, existing, members_json, gateway, timestamp)
                if existing['authority_gateway_id'] != gateway:
                    raise RoomConflictError('room_id already belongs to a different authority')
                return events.room_view(existing, idempotent=True)
            if sum(r['disbanded_at'] is None for r in rows['hosted_rooms']) >= MAX_ACTIVE_ROOMS:
                raise HostedRoomError('This host has too many active Group Chats. Delete one and try again.')
            row = dict(room_id=room_id, name=name, members_json=members_json, authority_gateway_id=gateway,
                       authority_epoch=1, next_seq=1, event_bytes=0, revision=1, created_at=timestamp, updated_at=timestamp, disbanded_at=None)
            rows['hosted_rooms'].append(row)
            return {**events.room_view({k: v for k, v in row.items() if k not in ('next_seq', 'disbanded_at')}), 'members': normalized}
        if owner is None:
            return self._run(placement, reduce, write=True)
        def owned(state, remote_fenced):
            auth.claim_owner(
                state, owner.epoch, room_id, owner.actor, owner.rule,
                create=True, check_authority_epoch=not remote_fenced,
            )
            return reduce(state.hosted)
        return self._run_profile_epoch(owner.epoch, owned, write=True)

    def rename_room(self, *, placement: HostedPlacement, room_id: str, event_id: str, name: str, now: float | None = None) -> Mapping[str, JsonValue]:
        timestamp, actor, payload = clock(now), _system_actor_json('room-control'), _payload_json({'name': name})
        def reduce(rows):
            current = events.active(rows, room_id)
            existing = find(rows['hosted_room_events'], room_id=room_id, event_id=event_id)
            if existing is not None:
                if existing['kind'] != 'room.renamed' or existing['payload_json'] != payload:
                    raise EventConflictError('event_id already exists with different immutable content')
                return {**events.room_view(current, idempotent=True), 'event': events.event_view(existing, idempotent=True)}
            event, size = events.insert_event(rows, current, event_id, 'room.renamed', actor, current['authority_epoch'], payload, timestamp)
            current.update(name=name, next_seq=current['next_seq']+1, event_bytes=current['event_bytes']+size,
                           revision=current['revision']+1, updated_at=timestamp)
            return {**events.room_view(current), 'event': events.event_view(event)}
        return self._run(placement, reduce, write=True)

    def append_event(self, *, placement: HostedPlacement, room_id: str, event_id: str, kind: str, actor: Mapping[str, str], payload: Mapping[str, JsonValue], authority_gateway_id: str, authority_epoch: int, expected_latest_seq: int | None = None, control_reserve: bool = False, now: float | None = None) -> Mapping[str, JsonValue]:
        normalized = dict(actor)
        actor_json, payload_json, timestamp = _actor_json(normalized), _payload_json(dict(payload)), clock(now)
        return self._run(placement, lambda rows: events.append(rows, room_id=room_id, event_id=event_id, kind=kind,
            actor=normalized, actor_json=actor_json, payload_json=payload_json, authority_gateway_id=authority_gateway_id,
            authority_epoch=authority_epoch, expected_latest_seq=expected_latest_seq, control_reserve=control_reserve, now=timestamp), write=True)

    def save_room_settings(self, *, placement: HostedPlacement, room_id: str, event_id: str, purpose: str, notes: str, routing: str | None, lead_member_id: str | None, seated_member_ids: Collection[str], authority_gateway_id: str, authority_epoch: int, now: float | None = None) -> Mapping[str, JsonValue]:
        actor, seated, timestamp = dict(_CONTEXT_ACTOR), frozenset(seated_member_ids), clock(now)
        actor_json = _actor_json(actor)
        def reduce(rows):
            first = find(rows['hosted_room_events'], room_id=room_id, event_id=event_id)
            original = json.loads(first['payload_json']) if first is not None and first['kind'] == CONTEXT_EVENT_KIND else None
            current = {**_EMPTY_CONTEXT, **original} if original is not None else context_from_payload(events.latest_payload(rows, room_id, CONTEXT_EVENT_KIND, None))
            context = validate_context(purpose, notes, current['routing'] if routing is None else routing,
                                       current['lead_member_id'] if lead_member_id is None else lead_member_id)
            if first is None and context['routing'] == 'lead' and context['lead_member_id'] not in seated:
                raise HostedRoomError('the lead must be a member of this Group Chat')
            payload = context if original is None else retry_fields(context, original)
            event = events.append(rows, room_id=room_id, event_id=event_id, kind=CONTEXT_EVENT_KIND, actor=actor,
                actor_json=actor_json, payload_json=_payload_json(payload), authority_gateway_id=authority_gateway_id,
                authority_epoch=authority_epoch, expected_latest_seq=None, control_reserve=False, now=timestamp)
            return {'context': context, 'event': event}
        return self._run(placement, reduce, write=True)

    def disband_room(self, *, placement: HostedPlacement, room_id: str, expected_gateway_id: str, expected_epoch: int, now: float | None = None) -> Mapping[str, JsonValue]:
        timestamp = clock(now)
        def reduce(rows):
            current = find(rows['hosted_rooms'], room_id=room_id)
            replay = _disband_replay(rows, room_id, current)
            if replay is not None:
                return replay
            assert current is not None
            events.authority(current, expected_gateway_id, expected_epoch)
            owed = rows['hosted_room_owed_revokes']
            if any(r['room_id'] == room_id and r['held'] == 1 and r['expires_at'] > timestamp for r in owed):
                raise RoomHeldGrantsPendingError('Group chat grants still need revoking; retry Disband.')
            owed[:] = [r for r in owed if not (r['room_id'] == room_id and r['held'] == 1 and r['expires_at'] <= timestamp)]
            event, size = events.insert_event(rows, current, 'system:room-disbanded', 'room.disbanded',
                _system_actor_json('room-control'), current['authority_epoch'], _payload_json({'room_id': room_id}), timestamp, allow_control=True)
            current.update(disbanded_at=timestamp, updated_at=timestamp, revision=current['revision']+1,
                           next_seq=current['next_seq']+1, event_bytes=current['event_bytes']+size)
            events.retire(rows, room_id, timestamp)
            events.prune(rows, now=timestamp, max_gateway_event_bytes=MAX_GATEWAY_EVENT_BYTES)
            return dict(room_id=room_id, disbanded_at=timestamp, idempotent=False, event=events.event_view(event))
        if placement != 'profile':
            return self._run(placement, reduce, write=True)
        def profile(state):
            result = reduce(state.hosted)
            if not result['idempotent']:
                prefix = auth.MEMBER_HOMES_PREFIX+json.dumps([room_id], separators=(',', ':'))[:-1]+','
                state.authority['receipts'][:] = [r for r in state.authority['receipts'] if not r['key'].startswith(prefix)]
            return result
        return self._profile.run(profile, write=True)

    def claim_router_call(self, *, placement: HostedPlacement, room_id: str, discussion_event_id: str, owner: str, expires_at: float, now: float | None = None) -> bool:
        timestamp = clock(now)
        def reduce(rows):
            key = dict(room_id=room_id, discussion_event_id=discussion_event_id)
            row = find(rows['hosted_room_router_claims'], **key)
            if row is not None and row['expires_at'] > timestamp:
                return False
            put(rows['hosted_room_router_claims'], key, dict(owner=owner, expires_at=float(expires_at)))
            return True
        return self._run(placement, reduce, write=True)

    def release_router_call(self, *, placement: HostedPlacement, room_id: str, discussion_event_id: str, owner: str) -> None:
        def reduce(rows):
            row = find(rows['hosted_room_router_claims'], room_id=room_id, discussion_event_id=discussion_event_id, owner=owner)
            if row is not None:
                rows['hosted_room_router_claims'].remove(row)
        self._run(placement, reduce, write=True)

    def prune_disbanded_rooms(self, *, placement: HostedPlacement, now: float | None = None) -> int:
        timestamp = clock(now)
        return self._run(placement, lambda rows: events.prune(rows, now=timestamp), write=True)

    def _meta(self, key: str) -> str | None:
        return self._profile.run(lambda state: (row['value'] if (row := find(state.authority['receipts'], key=key)) is not None else None), write=False)

    def owner(self, room_id: str) -> str | None:
        return self._meta(auth.OWNER_PREFIX+room_id)

    def owned_rooms(self) -> frozenset[str]:
        # SQLite LIKE folds ASCII, not Unicode, even on this fixed prefix.
        prefix = auth.OWNER_PREFIX
        return self._profile.run(lambda state: frozenset(r['key'][len(prefix):] for r in state.authority['receipts']
            if r['key'][:len(prefix)].translate(str.maketrans('ABCDEFGHIJKLMNOPQRSTUVWXYZ', 'abcdefghijklmnopqrstuvwxyz')) == prefix), write=False)

    def probe_room_owner(self, room_id: str) -> bool:
        return self.owner(room_id) is not None

    def member_homes(self, *, room_id: str, member_id: str) -> tuple[str, ...]:
        value = self._meta(auth.member_key(room_id, member_id))
        return tuple(json.loads(value)) if value is not None else ()

    def attempt_home(self, *, room_id: str, member_id: str, task_id: str, generation: int) -> str | None:
        return self._meta(auth.attempt_key(room_id, member_id, task_id, generation))

    def stopping_attempt_homes(self, *, room_id: str, member_id: str) -> tuple[str, ...]:
        return self._profile.run(lambda state: tuple(dict.fromkeys(home for home, live in
            auth.attempt_homes(state, room_id, member_id, auth.STOPPING).values() if live)), write=False)

    def transport_binding(self, session_id: str) -> str | None:
        return self._meta(auth.TRANSPORT_PREFIX+session_id)

    def member_authorized(self, guard: HostedMemberGuard, *, epoch: int, operation: str) -> bool:
        return self._run_profile_epoch(
            epoch,
            lambda state, _remote_fenced: auth.member_authorized(state, guard, operation=operation),
            write=False,
        )

    def list_rooms(self, *, placement: HostedPlacement, include_disbanded: bool = False, limit: int = 500, offset: int = 0) -> list[Mapping[str, JsonValue]]:
        return self._run(placement, lambda rows: [events.room_view(r) for r in row_limit(sorted(
            (r for r in rows['hosted_rooms'] if r['disbanded_at'] is None or include_disbanded),
            key=lambda r: (-r['updated_at'], r['room_id']))[max(0, offset):], limit)], write=False)

    def room_state(self, *, placement: HostedPlacement, room_id: str, include_disbanded: bool = False) -> Mapping[str, JsonValue]:
        def reduce(rows):
            current = events.active(rows, room_id, include_disbanded=include_disbanded)
            claims = [r for r in rows['hosted_room_events'] if r['room_id'] == room_id and r['kind'] == 'authority.claimed' and r['authority_epoch'] == current['authority_epoch']]
            claim = max(claims, key=lambda r: r['seq']) if claims else None
            return {**events.room_view(current), **({'authority_claim': events.event_view(claim)} if claim else {})}
        return self._run(placement, reduce, write=False)

    def read_events(self, *, placement: HostedPlacement, room_id: str, since_seq: int = 0, limit: int = 100, include_disbanded: bool = False) -> Mapping[str, JsonValue]:
        return self._run(placement, lambda rows: events.read_page(rows, room_id=room_id, since_seq=since_seq, limit=limit, include_disbanded=include_disbanded), write=False)

    def probe_hosted_room(self, *, placement: HostedPlacement, room_id: str) -> bool:
        return self._run(placement, lambda rows: any(r['room_id'] == room_id and r['disbanded_at'] is None for r in rows['hosted_rooms']), write=False)

    def latest_event_payload(self, *, placement: HostedPlacement, room_id: str, kind: str, before_seq: int | None = None) -> Mapping[str, JsonValue] | None:
        return self._run(placement, lambda rows: events.latest_payload(rows, room_id, kind, before_seq), write=False)

    def event_by_id(self, *, placement: HostedPlacement, room_id: str, event_id: str) -> Mapping[str, JsonValue] | None:
        def reduce(rows):
            row = find(rows['hosted_room_events'], room_id=room_id, event_id=event_id)
            return events.event_view(row) if row is not None else None
        return self._run(placement, reduce, write=False)

    def fenced_room_ids(self, *, handoff_gateway_id: str) -> frozenset[str]:
        return self._run('shared', lambda rows: frozenset(r['room_id'] for r in rows['hosted_rooms'] if r['authority_gateway_id'] == handoff_gateway_id
            and r['disbanded_at'] is None and find(rows['hosted_room_gateway_handoffs'], room_id=r['room_id']) is None), write=True)

    def record_room_handoff(self, *, room_ids: Collection[str], now: float | None = None) -> None:
        timestamp, wanted = clock(now), sorted(set(room_ids))
        def reduce(rows):
            for room_id in wanted:
                if find(rows['hosted_room_gateway_handoffs'], room_id=room_id) is None:
                    rows['hosted_room_gateway_handoffs'].append(dict(room_id=room_id, handed_at=timestamp))
        self._run('shared', reduce, write=True)

    def handed_room_ids(self, *, handoff_gateway_id: str) -> frozenset[str]:
        return self._run('shared', lambda rows: frozenset(r['room_id'] for r in rows['hosted_rooms'] if r['authority_gateway_id'] == handoff_gateway_id), write=False)

    def import_fenced_rooms(self, *, epoch: int | None, room_ids: Collection[str], owner: str, local_gateway_id: str, handoff_gateway_id: str, now: float | None = None) -> int:
        if epoch is not None:
            self._prepare_epoch(epoch)
        timestamp, wanted = clock(now), set(room_ids)
        def prepare(_state):
            remote_fenced = (
                fence_remote_epoch(self._transfer, self._remote_ctx, epoch, write=True)
                if epoch is not None
                else False
            )
            def reduce(state):
                if epoch is not None and not remote_fenced:
                    check_epoch(state, epoch, write=True)
                return _import(state, wanted, owner, local_gateway_id, handoff_gateway_id, timestamp)
            return reduce
        return self._transfer.run_prepared(prepare, write=True)


def _adopt(rows, current, members_json, gateway, timestamp):
    target_epoch = current['authority_epoch']+1
    event, size = events.insert_event(rows, current, 'system:authority-adopted', 'authority.claimed',
        _system_actor_json('authority-control'), target_epoch, _claim_payload_json('legacy', gateway, target_epoch), timestamp, allow_control=True)
    current.update(members_json=members_json, authority_gateway_id=gateway, authority_epoch=target_epoch,
                   next_seq=current['next_seq']+1, revision=current['revision']+1, event_bytes=current['event_bytes']+size, updated_at=timestamp)
    auth.freeze_authority(rows, current['room_id'], gateway, target_epoch)
    return {**events.room_view(current, idempotent=True), 'adopted': True, 'claim_event': events.event_view(event)}


def _disband_replay(rows, room_id, current):
    if current is None:
        retired = find(rows['hosted_room_retired_ids'], room_id=room_id)
        if retired is None:
            raise RoomNotFoundError('hosted room not found')
        return dict(room_id=room_id, disbanded_at=float(retired['retired_at']), idempotent=True, history_expired=True)
    if current['disbanded_at'] is None:
        return None
    events.retire(rows, room_id, current['disbanded_at'])
    event = find(rows['hosted_room_events'], room_id=room_id, event_id='system:room-disbanded')
    return dict(room_id=room_id, disbanded_at=float(current['disbanded_at']), idempotent=True,
                **({'event': events.event_view(event, idempotent=True)} if event is not None else {}))


def _import(state, wanted, owner, local_id, handoff_id, timestamp):
    rows, source = state.hosted, state.shared
    known = {r['room_id'] for label in ('hosted_rooms', 'hosted_room_retired_ids') for r in rows[label]}
    missing = wanted-known
    copied = {r['room_id'] for r in source['hosted_rooms'] if r['room_id'] in missing}
    skip = {'hosted_room_driver_leases', 'hosted_room_router_claims', 'hosted_room_legacy_imports',
            'hosted_room_gateway_handoffs', 'hosted_room_member_sessions'}
    for label in sorted(rows, key=lambda label: (label != 'hosted_rooms', label)):
        if label in skip:
            continue
        for row in source[label]:
            if 'room_id' in row and row['room_id'] in missing:
                if label in ('hosted_room_work_records_source', 'hosted_room_work_records_pending', 'hosted_room_work_records_invalid'):
                    import_evidence(rows, label, row)
                else:
                    rows[label].append(copy.deepcopy(row))
    for room_id in sorted(missing):
        current = find(rows['hosted_rooms'], room_id=room_id)
        if current is None:
            continue
        target_epoch = current['authority_epoch']+1
        event_id, kind, actor_json, payload_json = _control_event('claimed', target_epoch,
            dict(previous_gateway_id=handoff_id, authority_gateway_id=local_id, authority_epoch=target_epoch))
        # Original handoff control append does not consume the ordinary budget.
        rows['hosted_room_events'].append(dict(room_id=room_id, seq=current['next_seq'], event_id=event_id,
            kind=kind, actor_json=actor_json, authority_epoch=target_epoch, payload_json=payload_json, created_at=timestamp))
        current.update(authority_gateway_id=local_id, authority_epoch=target_epoch, next_seq=current['next_seq']+1,
            revision=current['revision']+1, updated_at=timestamp)
        auth.freeze_authority(rows, room_id, local_id, target_epoch)
        if find(state.authority['receipts'], key=auth.OWNER_PREFIX+room_id) is None:
            state.authority['receipts'].append({'key': auth.OWNER_PREFIX+room_id, 'value': owner})
    return len(copied)
