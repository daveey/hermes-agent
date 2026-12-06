"""Original history authorization on a single scoped session/raw-receipt cut.

This read never claims history. A later receipted mutation must re-observe and
claim within its own joined write; this result confers no durable authority.
"""
from __future__ import annotations

from session_rules.legacy_local import binding_names, legacy_account_label, legacy_history_row, same_owner

from ...core.errors import AuthorityRefusal
from .._worker_graph_rows import bad
from .transaction import CoordinationClient

_COLUMNS = {'id', 'source', 'user_id', 'session_key', 'chat_id', 'origin_json', 'profile_name'}
_ROUTES = ('session_key', 'chat_id', 'origin_json')


def observe(client: CoordinationClient, session_id: str):
    out = client.call('runtime/sessions/history-authorization', session_id=session_id)
    if out.keys() != {'session', 'binding'}:
        raise bad()
    row, binding = out['session'], out['binding']
    if (row is not None and (not isinstance(row, dict) or row.keys() != _COLUMNS
            or row['id'] != session_id or not isinstance(row['id'], str) or not row['id']
            or any(not isinstance(row[name], (str, type(None))) for name in _COLUMNS - {'id'}))):
        raise bad()
    if (not isinstance(binding, dict) or binding.keys() != {'present', 'value'}
            or type(binding['present']) is not bool or not isinstance(binding['value'], (str, type(None)))
            or (not binding['present'] and binding['value'] is not None)):
        raise bad()
    return row, binding


def authorize(row, binding, *, own_profile, subject, may_create, native_transport, owner):
    if row is None or any(row[name] for name in _ROUTES):
        return False
    user = None if legacy_account_label(row) else row['user_id']
    if native_transport is not None and not binding['present']:
        own = row['profile_name'] in (None, '', own_profile or 'default')
        if not (own and user and same_owner(user, subject, owner)) and not native_transport:
            raise AuthorityRefusal('permission_denied')
    if binding['present']:
        if not binding_names(binding['value'], subject, owner):
            raise AuthorityRefusal('permission_denied')
        return True
    if row['source'] != 'import' and not legacy_history_row(row, owner):
        return False
    if user and not same_owner(row['user_id'], subject, owner):
        raise AuthorityRefusal('permission_denied')
    if not may_create:
        raise AuthorityRefusal('permission_denied')
    return True
