"""Hosted replica public operations over a single typed placement CAS.

Promotion publishes the authority, copied log, claim and replica deletion
atomically; no local database, provisioning or error fallback is involved.
"""
from __future__ import annotations

import copy
import json
from collections.abc import Mapping
from typing import Any

from ...core.identity import JsonValue
from ...gateway.hosted_rooms import (
    HostedPlacement, ReplicaEpochRegressionError, ReplicaError, ReplicaGapError, ReplicaPage, RoomConflictError,
)
from session_rules.hosted_rooms import (
    MAX_REPLICA_EVENT_BYTES, MAX_REPLICA_ROOMS, _actor_json, _control_event, _event_bytes, _payload_json, clock, utf8_len,
)
from .hosted_authority import freeze_authority
from .hosted_graph import HostedPlacementTransaction
from .hosted_rows import find


def control(rows: dict[str, Any], room_id: str, seq: int, epoch: int, event: tuple[str, str, str, str], now: float) -> None:
    event_id, kind, actor_json, payload_json = event
    rows['hosted_room_events'].append(dict(room_id=room_id, seq=seq, event_id=event_id, kind=kind,
                                         actor_json=actor_json, authority_epoch=epoch, payload_json=payload_json, created_at=now))


class CPHostedRoomReplicas:
    def __init__(self, profile: HostedPlacementTransaction, shared: HostedPlacementTransaction) -> None:
        self._placements = {'profile': profile, 'shared': shared}

    def _run(self, placement: HostedPlacement, reducer: Any, *, write: bool) -> Any:
        if placement not in self._placements:
            raise ValueError('unknown hosted placement')
        return self._placements[placement].run(lambda state: reducer(state.hosted), write=write)

    def ingest_page(self, *, placement: HostedPlacement, room_id: str, room_name: str, members_json: str, page: ReplicaPage, now: float | None = None) -> Mapping[str, JsonValue]:
        events, timestamp = list(page.events), clock(now)
        authority = {'gateway_id': page.authority_gateway_id, 'epoch': page.authority_epoch}
        def reduce(rows):
            row = find(rows['hosted_room_replicas'], room_id=room_id)
            if row is None and len(rows['hosted_room_replicas']) >= MAX_REPLICA_ROOMS:
                raise ReplicaError('replica room capacity exhausted')
            stored_epoch, last_seq, stored_bytes = (0, 0, 0) if row is None else (
                int(row['authority_epoch']), int(row['last_seq']), int(row['event_bytes']))
            if authority['epoch'] < stored_epoch:
                raise ReplicaEpochRegressionError('page authority epoch is older than the stored replica epoch')
            unseen = [event for event in events if int(event['seq']) > last_seq]
            if unseen and int(unseen[0]['seq']) != last_seq + 1:
                raise ReplicaGapError('page skips sequences the replica has not stored')
            added = 0
            for event in unseen:
                size = _event_bytes(event)
                if stored_bytes + added + size > MAX_REPLICA_EVENT_BYTES:
                    raise ReplicaError('replica event storage exhausted')
                rows['hosted_room_replica_events'].append(dict(
                    room_id=room_id, seq=int(event['seq']), event_id=event['event_id'], kind=event['kind'],
                    actor_json=_actor_json(event['actor']), authority_epoch=event.get('authority_epoch'),
                    payload_json=_payload_json(event['payload']), created_at=float(event.get('created_at') or timestamp)))
                added += size
            new_last = int(unseen[-1]['seq']) if unseen else last_seq
            latest = page.latest_seq if page.latest_seq is not None else new_last
            values = dict(name=room_name, members_json=members_json, authority_gateway_id=authority['gateway_id'],
                          authority_epoch=authority['epoch'], last_seq=new_last, latest_seq=max(latest, new_last),
                          event_bytes=stored_bytes+added, updated_at=timestamp)
            if row is None:
                rows['hosted_room_replicas'].append(dict(room_id=room_id, created_at=timestamp, **values))
            else:
                row.update(values)
            return dict(room_id=room_id, stored_seq=new_last, ingested=len(unseen), authority=authority,
                        caught_up=new_last >= max(latest, new_last))
        return self._run(placement, reduce, write=True)

    def promote_replica(self, *, placement: HostedPlacement, room_id: str, local_gateway_id: str, reason: str = 'authority-unreachable', now: float | None = None) -> Mapping[str, JsonValue]:
        timestamp = clock(now)
        def reduce(rows):
            replica = find(rows['hosted_room_replicas'], room_id=room_id)
            if replica is None:
                raise ReplicaError('replica not found')
            if replica['authority_gateway_id'] == local_gateway_id:
                raise ReplicaError('this gateway already holds the room authority')
            if find(rows['hosted_rooms'], room_id=room_id) is not None:
                raise RoomConflictError('room_id already exists in the local authoritative store')
            if find(rows['hosted_room_retired_ids'], room_id=room_id) is not None:
                raise RoomConflictError('room_id belongs to a disbanded room')
            previous_gateway, previous_epoch = str(replica['authority_gateway_id']), int(replica['authority_epoch'])
            epoch, seq = previous_epoch+1, int(replica['last_seq'])+1
            claim = _control_event('claimed', epoch, dict(previous_gateway_id=previous_gateway,
                authority_gateway_id=local_gateway_id, authority_epoch=epoch, promoted_from_replica=True, reason=reason))
            rows['hosted_rooms'].append(dict(room_id=room_id, name=replica['name'], members_json=replica['members_json'],
                authority_gateway_id=local_gateway_id, authority_epoch=epoch, next_seq=seq+1,
                event_bytes=int(replica['event_bytes'])+utf8_len(*claim), revision=1, created_at=timestamp,
                updated_at=timestamp, disbanded_at=None))
            rows['hosted_room_events'].extend(copy.deepcopy([r for r in rows['hosted_room_replica_events'] if r['room_id'] == room_id]))
            control(rows, room_id, seq, epoch, claim, timestamp)
            rows['hosted_room_replica_events'][:] = [r for r in rows['hosted_room_replica_events'] if r['room_id'] != room_id]
            rows['hosted_room_replicas'].remove(replica)
            return dict(room_id=room_id, authority_gateway_id=local_gateway_id, authority_epoch=epoch,
                        previous_gateway_id=previous_gateway, previous_epoch=previous_epoch, claim_seq=seq, latest_seq=seq)
        return self._run(placement, reduce, write=True)

    def demote_room(self, *, placement: HostedPlacement, room_id: str, observed_gateway_id: str, observed_epoch: int, local_gateway_id: str, now: float | None = None) -> Mapping[str, JsonValue]:
        timestamp = clock(now)
        def reduce(rows):
            row = find(rows['hosted_rooms'], room_id=room_id)
            if row is None or row['disbanded_at'] is not None:
                raise ReplicaError('room not found in the local authoritative store')
            gateway, epoch = str(row['authority_gateway_id']), int(row['authority_epoch'])
            if gateway == observed_gateway_id and epoch == observed_epoch:
                return dict(room_id=room_id, authority_gateway_id=gateway, authority_epoch=epoch, idempotent=True)
            if observed_epoch <= epoch:
                raise ReplicaEpochRegressionError('observed epoch does not supersede the stored authority')
            if gateway != local_gateway_id:
                raise ReplicaError('room is not locally authoritative; nothing to demote')
            lost = _control_event('lost', observed_epoch, dict(previous_gateway_id=gateway,
                authority_gateway_id=observed_gateway_id, authority_epoch=observed_epoch))
            control(rows, room_id, int(row['next_seq']), observed_epoch, lost, timestamp)
            freeze_authority(rows, room_id, observed_gateway_id, observed_epoch)
            row.update(authority_gateway_id=observed_gateway_id, authority_epoch=observed_epoch,
                       next_seq=row['next_seq']+1, revision=row['revision']+1, updated_at=timestamp)
            return dict(room_id=room_id, authority_gateway_id=observed_gateway_id, authority_epoch=observed_epoch, idempotent=False)
        return self._run(placement, reduce, write=True)

    def replica_state(self, *, placement: HostedPlacement, room_id: str) -> Mapping[str, JsonValue]:
        def reduce(rows):
            row = find(rows['hosted_room_replicas'], room_id=room_id)
            if row is None:
                raise ReplicaError('replica not found')
            return dict(room_id=row['room_id'], name=row['name'], members=json.loads(row['members_json']),
                authority=dict(gateway_id=row['authority_gateway_id'], epoch=int(row['authority_epoch'])),
                last_seq=int(row['last_seq']), latest_seq=int(row['latest_seq']), event_bytes=int(row['event_bytes']),
                created_at=float(row['created_at']), updated_at=float(row['updated_at']))
        return self._run(placement, reduce, write=False)