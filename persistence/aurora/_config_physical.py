"""Owner-fenced public config writes; no detached session read or outcome replay."""
from __future__ import annotations

from typing import Any

from ..core.errors import AuthorityRefusal, PermanentStoreError
from ._base import Context
from ._runtime_physical import observation
from ._transport import quote
from .coordination_cp.original_cells import observe
from .coordination_cp.transaction import CoordinationClient
from ..sqlite.conversation._store.sessions import _parse_model_config


def config_value(ctx: Context, session_id: str, key: str, default: Any) -> Any:
    owner = ctx.coordination_owner
    if owner is None:
        raise PermanentStoreError('Physical configuration requires the existing owner')
    # One coherent owner-scoped cut. A projection GET followed by an original
    # read would mix revisions, and cannot recover duplicate labels or raw NULL.
    cut = observe(CoordinationClient(ctx.transport, owner), session_id)
    return _parse_model_config(cut.model_configs.get(session_id)).get(key, default)


def config_state(ctx: Context, session_id: str, payload: dict[str, Any]) -> None:
    ctx.require_writable()
    owner = ctx.coordination_owner
    if owner is None:
        raise PermanentStoreError('Physical configuration requires the existing owner')
    epoch = observation(ctx)['epoch']
    if epoch is None:
        raise AuthorityRefusal('stale_epoch')
    out = ctx.transport.request('PATCH', f'/v1/sessions/{quote(session_id)}/config-state',
        body={**payload,'physical_owner':{**owner.wire(),'epoch':epoch}}, entity_id=str(session_id))
    if (not isinstance(out, dict) or out.keys() != {'updated','session_id'} or type(out['updated']) is not bool
            or out['session_id'] not in (None, session_id) or (out['updated'] and out['session_id'] is None)):
        raise PermanentStoreError('Invalid physical configuration acknowledgement')
