"""Bounded selected physical recovery; no epoch translation or uncertain replay."""
from __future__ import annotations

from ...core.errors import PermanentStoreError


def recover(ctx, *, epoch: int, session_ids: list[str]) -> int:
    ctx.require_writable()
    if ctx.coordination_owner is None and ctx.runtime_scope is None:
        raise PermanentStoreError('Selected recovery requires a physical owner')
    if type(epoch) is not int or not 0 < epoch < 2**63:
        raise PermanentStoreError('Invalid selected recovery epoch')
    if type(session_ids) is not list or not 0 < len(session_ids) <= 1000:
        raise PermanentStoreError('Selected recovery requires a bounded nonempty session list')
    selected = []
    for sid in session_ids:
        if type(sid) is not str or not sid or len(sid) > 1024 or '\x00' in sid:
            raise PermanentStoreError('Invalid selected recovery session identity')
        try:
            sid.encode('utf-8')
        except UnicodeEncodeError as exc:
            raise PermanentStoreError('Invalid selected recovery session encoding') from exc
        selected.append(sid)
    if len(set(selected)) != len(selected):
        raise PermanentStoreError('Duplicate selected recovery session identity')
    out = ctx.transport.request('POST', '/v1/runtime/recover', body={
        'epoch': epoch, 'profile_name': ctx.profile, **ctx.runtime_fields(), 'session_ids': selected,
    }, entity='runtime')
    if (type(out) is not dict or out.keys() != {'recovered', 'recovered_workers'}
            or any(type(out[name]) is not int or not 0 <= out[name] < 2**63 for name in out)):
        raise PermanentStoreError('Invalid selected recovery acknowledgement')
    return out['recovered']
