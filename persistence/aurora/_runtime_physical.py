"""Original physical authority epoch over typed CP operations, never label epochs."""
from __future__ import annotations

from collections.abc import Iterable
from typing import Any

from ..core.errors import AuthorityRefusal, PermanentStoreError
from ._transport import quote
from ._base import Context
from .coordination_cp.transaction import proven_conflict

PATH = '/v1/coordination/runtime/'
MAX = 2**63 - 1


def observation(ctx: Context) -> dict[str, Any]:
    owner = ctx.coordination_owner
    if owner is None:
        raise PermanentStoreError('Physical runtime requires the existing coordination owner')
    out = ctx.transport.request('POST', PATH+'latest', body=owner.wire())
    if not isinstance(out, dict) or 'epoch' not in out or type(out.get('revision')) is not int or not 0 <= out['revision'] <= MAX:
        raise PermanentStoreError('Invalid physical runtime revision')
    epoch = out.get('epoch')
    if epoch is not None and (type(epoch) is not int or not 1 <= epoch <= MAX):
        raise PermanentStoreError('Invalid physical runtime epoch')
    if epoch is not None and (not isinstance(out.get('instance_id'), str) or not out['instance_id']):
        raise PermanentStoreError('Invalid physical runtime instance')
    return out


def admissions(ctx: Context, *, admission_id: str | None = None, session_id: str | None = None,
               statuses: Iterable[str] | None = None, request_id: str | None = None,
               principal_id: str | None = None, has_media: bool = False) -> list[dict[str, Any]]:
    owner = ctx.coordination_owner
    if owner is None:
        raise PermanentStoreError('Physical runtime requires the existing coordination owner')
    collected: list[dict[str, Any]] = []
    selected_statuses = sorted(set(statuses)) if statuses is not None else []
    after = None
    while True:
        body: dict[str, Any] = {**owner.wire(), 'limit': 500}
        if admission_id is not None:
            body['admission_id'] = admission_id
        if session_id is not None:
            body['session_id'] = session_id
        if request_id is not None:
            body['request_id'] = request_id
        if principal_id is not None:
            body['principal_id'] = principal_id
        if has_media:
            body['has_media'] = True
        if selected_statuses:
            body['statuses'] = selected_statuses
        if after is not None:
            body['after_seq'] = after
        out = ctx.transport.request('POST', PATH+'admissions/read', body=body)
        if (not isinstance(out, dict) or not isinstance(out.get('admissions'), list)
                or type(out.get('has_more')) is not bool or 'next_after_seq' not in out):
            raise PermanentStoreError('Invalid physical admission observation')
        rows = out['admissions']
        previous = after or 0
        for row in rows:
            if (not isinstance(row, dict) or type(row.get('seq')) is not int or row['seq'] <= previous
                    or not isinstance(row.get('admission_id'), str)):
                raise PermanentStoreError('Invalid physical admission row/order')
            previous = row['seq']
        collected.extend(rows)
        if not out['has_more']:
            if out['next_after_seq'] is not None:
                raise PermanentStoreError('Invalid physical admission cursor')
            return collected
        if not rows or type(out['next_after_seq']) is not int or out['next_after_seq'] != previous:
            raise PermanentStoreError('Invalid physical admission cursor')
        after = previous


def pending_ledger_status(ctx: Context, session_id: str) -> str | None:
    """A fresh original admission/worker cut, not paginated or label-filtered reads."""
    owner = ctx.coordination_owner
    if owner is None:
        raise PermanentStoreError('Physical runtime requires the existing coordination owner')
    out = ctx.transport.request('POST', PATH+'sessions/pending-ledger', body={
        **owner.wire(), 'session_id': session_id,
    })
    if not isinstance(out, dict) or out.keys() != {'pending_status'}:
        raise PermanentStoreError('Invalid physical pending ledger observation')
    status = out['pending_status']
    if status is not None and (not isinstance(status, str) or status not in {
        'queued', 'started', 'unknown', 'registered', 'running',
    }):
        raise PermanentStoreError('Invalid physical pending ledger status')
    return status


def lifecycle(ctx: Context, session_id: str, payload: dict[str, Any]) -> Any:
    """Existing lifecycle API, fenced again inside its atomic CP transaction.

    The observation is not mutation authority and cannot mint an absent epoch.
    A write or malformed acknowledgement has unknown outcome: never replay it.
    """
    ctx.require_writable()
    owner = ctx.coordination_owner
    body = dict(payload)
    if owner is not None:
        epoch = observation(ctx)['epoch']
        if epoch is None:
            raise AuthorityRefusal('stale_epoch')
        body['physical_owner'] = {**owner.wire(), 'epoch': epoch}
    else:
        body.update(ctx.rollback_owner_fields())
    out = ctx.transport.request('PATCH', f'/v1/sessions/{quote(session_id)}/lifecycle-state',
        body=body, entity_id=str(session_id))
    if owner is not None:
        if not isinstance(out, dict) or out.keys() != {'updated', 'session'} or type(out['updated']) is not bool:
            raise PermanentStoreError('Invalid physical lifecycle acknowledgement')
        row = out['session']
        identity = row.get('identity') if isinstance(row, dict) else None
        if (row is not None and (not isinstance(identity, dict) or identity.get('id') != session_id)) or (out['updated'] and row is None):
            raise PermanentStoreError('Invalid physical lifecycle acknowledgement')
    return out


def allocate(ctx: Context, instance_id: str) -> int:
    ctx.require_writable()
    owner = ctx.coordination_owner
    if owner is None:
        raise PermanentStoreError('Physical runtime requires the existing coordination owner')
    for _ in range(8):
        before = observation(ctx)
        try:
            out = ctx.transport.request('POST', PATH+'epochs', body={
                **owner.wire(), 'instance_id': instance_id, 'expected_revision': before['revision'],
            })
        except AuthorityRefusal as exc:
            if proven_conflict(exc):
                continue
            raise
        expected_epoch = 1 if before['epoch'] is None else before['epoch'] + 1
        if (not isinstance(out, dict) or type(out.get('epoch')) is not int or out['epoch'] != expected_epoch
                or type(out.get('revision')) is not int or out['revision'] != before['revision'] + 1
                or out.get('instance_id') != instance_id):
            # Committed-but-malformed ACK is unknown. Never reallocate it.
            raise PermanentStoreError('Invalid physical runtime allocation acknowledgement')
        return out['epoch']
    raise AuthorityRefusal('revision_conflict', field='runtime_epoch')
