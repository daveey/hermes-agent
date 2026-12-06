"""Current physical session creation through CP's CREATE/KEEP contract.

An absent epoch is not authority to allocate one. The PUT materializes source
and projection in one server transaction; unknown outcomes are never replayed.
"""
from __future__ import annotations

from ...core.errors import AuthorityRefusal, PermanentStoreError
from .._codec import new_session_body
from .._runtime_physical import observation
from .._transport import quote


def create(ctx, spec):
    ctx.require_writable()
    epoch = observation(ctx)['epoch']
    if epoch is None:
        raise AuthorityRefusal('stale_epoch')
    body = new_session_body(spec, ctx.profile)
    body['physical_owner'] = {**ctx.coordination_owner.wire(), 'epoch': epoch}
    out = ctx.transport.request('PUT', f'/v1/sessions/{quote(spec.session_id)}',
                                body=body, entity_id=str(spec.session_id))
    row = out.get('session') if type(out) is dict else None
    if (type(row) is not dict or row.get('id') != str(spec.session_id)
            or type(row.get('state_version')) is not int or row['state_version'] < 1):
        raise PermanentStoreError('Invalid physical creation acknowledgement')
    ctx.sync_pending_turn_lease(spec.session_id)
    return spec.session_id
