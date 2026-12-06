"""Complete hosted peer repository over fixed typed CP placement snapshots.

Every operation retains the original physical placement and atomic boundary;
remote run facts and evidence publish in the SAME hosted CAS. Explicit injection
only until the final all-repository constructor closure is ready.
"""
from __future__ import annotations

from collections.abc import Collection, Mapping, Sequence
from dataclasses import asdict
from typing import Any

from ...core.identity import JsonValue
from ...gateway import hosted_rooms as bounds
from ...gateway.hosted_rooms import (
    AuthorityConflictError, HostedPlacement, HostedRoomError, OwedRevokesFullError,
    RemoteRunIdentity, RemoteRunReceipt, RoomGrantClaims, RoomLinkRecord, grant_digest, room_grant_hard_expiry,
)
from session_rules.hosted_rooms import _claim_values, clock, room_grant_scope_key

from .hosted_graph import HostedPlacementTransaction
from .hosted_rows import find, limit as row_limit, put, room
from .hosted_work import capture_transition

IDENTITY = ('room_id', 'home_install_id', 'authority_gateway_id', 'authority_epoch', 'member_id',
            'target_install_id', 'target_profile', 'task_id', 'execution_generation')
LINK = ('room_id', 'member_id', 'target_url', 'target_profile', 'grant', 'catalog_json',
        'cancellation_scope_id', 'trace_id', 'transport_security', 'status', 'updated_at')
RESERVATION = ('room_id', 'member_id', 'target_profile', 'authority_gateway_id', 'authority_epoch')
OWED = 'hosted_room_owed_revokes'


def owe(rows: dict[str, Any], *, room_id: str, member_id: str, target_url: str, grant: str,
        expires_at: float, now: float, held: bool = False) -> None:
    expiry = min(float(expires_at), now + bounds.MAX_OWED_REVOKE_SECONDS)
    key = dict(room_id=room_id, member_id=member_id, grant_digest=grant_digest(grant))
    owed = rows[OWED]
    if find(owed, **key) is not None:
        return
    if sum(r['room_id'] == room_id and r['member_id'] == member_id for r in owed) >= bounds.MAX_OWED_REVOKES_PER_MEMBER:
        if held:
            raise HostedRoomError('too many held group chat grant revokes')
        raise OwedRevokesFullError('too many owed revokes for this group chat member')
    if len(owed) >= bounds.MAX_OWED_REVOKES:
        owed[:] = [r for r in owed if r['expires_at'] > now]
        if len(owed) >= bounds.MAX_OWED_REVOKES:
            raise OwedRevokesFullError('too many owed room grant revokes')
    owed.append({**key, 'target_url': target_url, 'grant': grant, 'expires_at': expiry,
                 'attempts': 0, 'next_attempt_at': now, 'created_at': now, 'held': int(held)})


def reservation_values(claims: RoomGrantClaims) -> dict[str, Any]:
    return dict(room_id=claims.room_id, member_id=claims.member_id, target_profile=claims.target_profile,
                authority_gateway_id=claims.authority_gateway_id, authority_epoch=int(claims.authority_epoch or 0))


def superseded(row: dict[str, Any], values: dict[str, Any]) -> bool:
    return (row['authority_epoch'] > values['authority_epoch'] or
            (row['authority_epoch'] == values['authority_epoch']
             and row['authority_gateway_id'] != values['authority_gateway_id']))


def live(row: dict[str, Any], now: float) -> bool:
    return row['expires_at'] > now and row['revoked_at'] is None


class CPHostedRoomPeers:
    def __init__(self, profile: HostedPlacementTransaction, shared: HostedPlacementTransaction) -> None:
        self._placements = {'profile': profile, 'shared': shared}

    def _run(self, placement: HostedPlacement, reducer: Any, *, write: bool) -> Any:
        if placement not in self._placements:
            raise ValueError('unknown hosted placement')
        return self._placements[placement].run(lambda state: reducer(state.hosted), write=write)

    def upsert_room_link_record(self, *, placement: HostedPlacement, record: RoomLinkRecord, max_links: int, hold_replaced: bool = False) -> None:
        timestamp = clock(None)
        def reduce(rows):
            key = dict(room_id=record.room_id, member_id=record.member_id)
            existing = find(rows['hosted_room_links'], **key)
            if existing is None and len(rows['hosted_room_links']) >= max_links:
                raise HostedRoomError('too many stored room links')
            if (existing is not None and hold_replaced and existing['grant'] != record.grant
                    and room_grant_hard_expiry(existing['grant']) > room_grant_hard_expiry(record.grant)):
                owe(rows, **key, target_url=existing['target_url'], grant=existing['grant'],
                    expires_at=room_grant_hard_expiry(existing['grant']), now=timestamp, held=True)
            put(rows['hosted_room_links'], key, {k: getattr(record, k) for k in LINK})
            digest = grant_digest(record.grant)
            rows[OWED][:] = [r for r in rows[OWED] if not (r['room_id'] == record.room_id
                            and r['member_id'] == record.member_id and r['grant_digest'] == digest and r['held'] == 1)]
        self._run(placement, reduce, write=True)

    def update_room_link_status(self, *, placement: HostedPlacement, room_id: str, member_id: str, status: str, now: float | None = None) -> bool:
        timestamp = clock(now)
        def reduce(rows):
            row = find(rows['hosted_room_links'], room_id=room_id, member_id=member_id)
            if row is not None:
                row.update(status=status, updated_at=timestamp)
            return row is not None
        return self._run(placement, reduce, write=True)

    def delete_room_link_records(self, *, placement: HostedPlacement, room_id: str) -> int:
        def reduce(rows):
            before = len(rows['hosted_room_links'])
            rows['hosted_room_links'][:] = [r for r in rows['hosted_room_links'] if r['room_id'] != room_id]
            return before-len(rows['hosted_room_links'])
        return self._run(placement, reduce, write=True)

    def revoke_room_grant_scope(self, *, placement: HostedPlacement, claims: RoomGrantClaims, expires_at: float, now: float | None = None) -> None:
        fields, timestamp, expiry = asdict(claims), clock(now), float(expires_at)
        scope_key = room_grant_scope_key(fields)
        if expiry <= timestamp:
            return
        def reduce(rows):
            revoked = rows['hosted_room_revoked_grants']
            revoked[:] = [r for r in revoked if r['expires_at'] > timestamp]
            row = find(revoked, scope_key=scope_key)
            put(revoked, {'scope_key': scope_key}, {
                'expires_at': max(row['expires_at'], expiry) if row else expiry,
                'revoked_before': max(row['revoked_before'], timestamp) if row else timestamp})
            values: dict[str, Any] = dict(_claim_values(fields, ('room_id', 'member_id', 'target_profile', 'authority_gateway_id')))
            values['authority_epoch'] = int(fields.get('authority_epoch') or 0)
            for reservation in rows['hosted_room_peer_reservations']:
                if all(reservation[k] == v for k, v in values.items()):
                    reservation.update(revoked_at=timestamp, updated_at=timestamp)
        self._run(placement, reduce, write=True)

    def reserve_peer_room(self, *, placement: HostedPlacement, claims: RoomGrantClaims, expires_at: float, now: float | None = None) -> None:
        timestamp, expiry, values = clock(now), float(expires_at), reservation_values(claims)
        if expiry <= timestamp:
            raise HostedRoomError('peer room reservation must expire in the future')
        def reduce(rows):
            reservations = rows['hosted_room_peer_reservations']
            reservations[:] = [r for r in reservations if r['expires_at'] > timestamp]
            candidates = [r for r in reservations if r['room_id'] == values['room_id']
                          and r['target_profile'] == values['target_profile'] and live(r, timestamp)]
            if any(superseded(r, values) for r in candidates):
                raise AuthorityConflictError('peer room reservation authority changed')
            for row in reservations:
                if (row['room_id'] == values['room_id'] and row['target_profile'] == values['target_profile']
                        and row['authority_epoch'] < values['authority_epoch'] and row['revoked_at'] is None):
                    row.update(revoked_at=timestamp, updated_at=timestamp)
            key = {k: values[k] for k in RESERVATION[:3]}
            existing = find(reservations, **key)
            if existing is not None and superseded(existing, values):
                raise AuthorityConflictError('peer room reservation authority changed')
            if existing is None:
                reservations.append({**values, 'expires_at': expiry, 'revoked_at': None,
                                     'created_at': timestamp, 'updated_at': timestamp})
            else:
                existing.update(values, expires_at=max(existing['expires_at'], expiry), revoked_at=None, updated_at=timestamp)
        self._run(placement, reduce, write=True)

    def upsert_remote_run_receipt(self, *, placement: HostedPlacement, receipt: RemoteRunReceipt, now: float | None = None) -> None:
        timestamp, key = clock(now), {k: getattr(receipt, k) for k in IDENTITY}
        def reduce(rows):
            existing = find(rows['hosted_room_remote_runs'], **key)
            if existing is not None:
                if (existing['run_id'], existing['session_id']) != (receipt.run_id, receipt.session_id):
                    raise HostedRoomError('remote run receipt conflicts with its logical task')
                existing['updated_at'] = timestamp
                return
            rows['hosted_room_remote_runs'].append({**key, 'run_id': receipt.run_id, 'session_id': receipt.session_id,
                                                    'created_at': timestamp, 'updated_at': timestamp})
            capture_transition(rows, receipt.room_id)
        self._run(placement, reduce, write=True)

    def retire_room_link_records(self, *, placement: HostedPlacement, room_id: str, owe_routes: bool = False, revoked_digests: Collection[str] | None = None, now: float | None = None) -> int:
        timestamp = clock(now)
        digests = None if revoked_digests is None else set(revoked_digests)
        def reduce(rows):
            links = sorted((r for r in rows['hosted_room_links'] if r['room_id'] == room_id), key=lambda r: r['member_id'])
            for row in links if owe_routes else ():
                owe(rows, room_id=room_id, member_id=row['member_id'], target_url=row['target_url'], grant=row['grant'],
                    expires_at=room_grant_hard_expiry(row['grant']), now=timestamp)
            rows['hosted_room_links'][:] = [r for r in rows['hosted_room_links'] if r['room_id'] != room_id]
            if owe_routes:
                for row in rows[OWED]:
                    if row['room_id'] == room_id and row['held'] == 1:
                        row.update(held=0, next_attempt_at=timestamp)
            else:
                rows[OWED][:] = [r for r in rows[OWED] if not (r['room_id'] == room_id and r['held'] == 1
                                and (digests is None or r['grant_digest'] in digests))]
            return len(links)
        return self._run(placement, reduce, write=True)

    def owe_room_grant_revoke(self, *, placement: HostedPlacement, room_id: str, member_id: str, target_url: str, grant: str, expires_at: float, now: float | None = None) -> None:
        timestamp = clock(now)
        self._run(placement, lambda rows: owe(rows, room_id=room_id, member_id=member_id, target_url=target_url,
                                             grant=grant, expires_at=expires_at, now=timestamp), write=True)

    def hold_room_grant_revoke(self, *, placement: HostedPlacement, room_id: str, member_id: str, target_url: str, grant: str, expires_at: float, now: float | None = None) -> None:
        timestamp = clock(now)
        def reduce(rows):
            current = room(rows, room_id)
            try:
                owe(rows, room_id=room_id, member_id=member_id, target_url=target_url, grant=grant,
                    expires_at=expires_at, now=timestamp, held=current['disbanded_at'] is None)
            except OwedRevokesFullError as exc:
                if current['disbanded_at'] is None:
                    raise HostedRoomError('too many held group chat grant revokes') from exc
                raise
        self._run(placement, reduce, write=True)

    def settle_room_grant_revoke(self, *, placement: HostedPlacement, room_id: str, member_id: str, grant_digest: str, retry_at: float | None = None) -> None:
        key = dict(room_id=room_id, member_id=member_id, grant_digest=grant_digest)
        def reduce(rows):
            row = find(rows[OWED], **key)
            if row is not None:
                if retry_at is None:
                    rows[OWED].remove(row)
                else:
                    row.update(attempts=row['attempts']+1, next_attempt_at=float(retry_at))
        self._run(placement, reduce, write=True)

    def drop_remote_run_receipt(self, *, placement: HostedPlacement, identity: RemoteRunIdentity, run_id: str) -> bool:
        key = {k: getattr(identity, k) for k in IDENTITY}
        def reduce(rows):
            row = find(rows['hosted_room_remote_runs'], **key, run_id=run_id)
            if row is None:
                return False
            rows['hosted_room_remote_runs'].remove(row)
            capture_transition(rows, identity.room_id)
            return True
        return self._run(placement, reduce, write=True)

    def room_has_peer_obligations(self, *, placement: HostedPlacement, room_id: str, now: float | None = None) -> bool:
        timestamp = clock(now)
        return self._run(placement, lambda rows: any(r['room_id'] == room_id for r in rows['hosted_room_links'])
                         or any(r['room_id'] == room_id and r['expires_at'] > timestamp for r in rows[OWED]), write=False)

    def owes_room_grant_revokes(self, *, placement: HostedPlacement) -> bool:
        return self._run(placement, lambda rows: bool(rows[OWED]), write=False)

    def due_room_grant_revokes(self, *, placement: HostedPlacement, limit: int, now: float | None = None) -> Sequence[Mapping[str, JsonValue]]:
        timestamp = clock(now)
        def reduce(rows):
            due = [r for r in rows[OWED] if r['held'] == 0 and r['next_attempt_at'] <= timestamp and r['expires_at'] > timestamp]
            due.sort(key=lambda r: (r['next_attempt_at'], r['created_at']))
            return ([{k: r[k] for k in ('room_id', 'member_id', 'grant_digest', 'target_url', 'grant', 'attempts')}
                     for r in row_limit(due, int(limit))], any(r['expires_at'] <= timestamp for r in rows[OWED]))
        result, expired = self._run(placement, reduce, write=False)
        if expired:
            def prune(rows):
                rows[OWED][:] = [r for r in rows[OWED] if r['expires_at'] > timestamp]
            self._run(placement, prune, write=True)
        return result

    def held_room_grant_revokes(self, *, placement: HostedPlacement, room_id: str, now: float | None = None) -> Sequence[Mapping[str, JsonValue]]:
        timestamp = clock(now)
        def reduce(rows):
            rows[OWED][:] = [r for r in rows[OWED] if not (r['room_id'] == room_id and r['held'] == 1 and r['expires_at'] <= timestamp)]
            return [{k: r[k] for k in ('target_url', 'grant')} for r in sorted(rows[OWED], key=lambda r: (r['member_id'], r['grant_digest']))
                    if r['room_id'] == room_id and r['held'] == 1 and r['expires_at'] > timestamp]
        return self._run(placement, reduce, write=True)

    def list_room_link_records(self, *, placement: HostedPlacement) -> Sequence[Mapping[str, JsonValue]]:
        return self._run(placement, lambda rows: [{k: r[k] for k in LINK} for r in sorted(
            rows['hosted_room_links'], key=lambda r: (r['room_id'], r['member_id']))], write=False)

    def room_grant_is_revoked(self, *, placement: HostedPlacement, claims: RoomGrantClaims, now: float | None = None) -> bool:
        timestamp, scope_key, issued = clock(now), room_grant_scope_key(asdict(claims)), float(claims.issued_at or 0)
        def reduce(rows):
            row = find(rows['hosted_room_revoked_grants'], scope_key=scope_key)
            return row is not None and row['expires_at'] > timestamp and issued <= row['revoked_before']
        return self._run(placement, reduce, write=False)

    def peer_room_grant_is_current(self, *, placement: HostedPlacement, claims: RoomGrantClaims, now: float | None = None) -> bool:
        timestamp, key = clock(now), reservation_values(claims)
        return self._run(placement, lambda rows: any(all(r[k] == v for k, v in key.items()) and live(r, timestamp)
                         for r in rows['hosted_room_peer_reservations']), write=False)

    def probe_peer_room_reservation(self, *, placement: HostedPlacement, room_id: str, target_profile: str, now: float | None = None) -> bool:
        timestamp = clock(now)
        return self._run(placement, lambda rows: any(r['room_id'] == room_id and r['target_profile'] == target_profile
                         and live(r, timestamp) for r in rows['hosted_room_peer_reservations']), write=False)

    def remote_run_receipt(self, *, placement: HostedPlacement, identity: RemoteRunIdentity) -> Mapping[str, JsonValue] | None:
        key = {k: getattr(identity, k) for k in IDENTITY}
        return self._run(placement, lambda rows: find(rows['hosted_room_remote_runs'], **key), write=False)
