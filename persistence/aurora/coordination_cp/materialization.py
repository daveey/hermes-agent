"""Current physical session creation through CP's CREATE/KEEP contract.

An absent epoch is not authority to allocate one. Only this CREATE/KEEP PUT may
retry a lost reply: CP keeps existing original cells and rechecks owner/epoch.
"""
from __future__ import annotations

from ...core.errors import AuthorityRefusal, PermanentStoreError, StoreUnavailable
from .._codec import new_session_body
from .._runtime_physical import observation
from .._transport import quote


def put_session(ctx, session_id, body, *, ensure: bool = False):
    """One bounded lost-ACK retry, with the exact canonical ID, owner, epoch and payload.

    CP's physical materializer (and typed /ensure) is CREATE/KEEP, not UPDATE: a committed first
    request returns the existing original session without resetting it. Do not
    retry graph reservation, admissions, prompts, explicit refusals or bad ACKs.
    """
    from hermes_cli.control_plane import ControlPlaneError

    path = f'/v1/sessions/{quote(session_id)}' + ('/ensure' if ensure else '')
    try:
        return ctx.transport.request('PUT', path, body=body, entity_id=str(session_id))
    except StoreUnavailable as exc:
        cause = exc.__cause__
        # Only normalized no-status transport loss, not a closed store or a
        # malformed JSON response. HTTP refusals retain their normal semantics.
        if (not isinstance(cause, ControlPlaneError) or cause.status is not None
                or str(cause).endswith(': non-JSON response')):
            raise
    except TimeoutError:
        # urllib can time out while reading the response, outside _open().
        pass
    return ctx.transport.request('PUT', path, body=body, entity_id=str(session_id))


def create(ctx, spec):
    ctx.require_writable()
    epoch = observation(ctx)['epoch']
    if epoch is None:
        raise AuthorityRefusal('stale_epoch')
    body = new_session_body(spec, ctx.profile)
    body['physical_owner'] = {**ctx.coordination_owner.wire(), 'epoch': epoch}
    out = put_session(ctx, spec.session_id, body)
    row = out.get('session') if type(out) is dict else None
    if (type(row) is not dict or row.get('id') != str(spec.session_id)
            or type(row.get('state_version')) is not int or row['state_version'] < 1):
        raise PermanentStoreError('Invalid physical creation acknowledgement')
    ctx.sync_pending_turn_lease(spec.session_id)
    return spec.session_id
