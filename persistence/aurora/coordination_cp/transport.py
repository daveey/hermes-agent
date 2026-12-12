"""Refuse unported label routes before a physical public store can use them.

Owner-bound reducers coexist with legacy adapters during the port. Merely
passing Context.coordination_owner cannot authorize an adapter which ignores it.
"""
from __future__ import annotations

from ...core.errors import CapabilityUnsupported, StoreUnavailable
from .snapshots import HASH, PATH
from .transaction import Owner


def _fenced_admission_write(method: str, path: str) -> bool:
    if not path.startswith('/v1/admissions/'):
        return False
    tail = path[len('/v1/admissions/'):]
    if method == 'PATCH':
        return bool(tail) and '/' not in tail
    if method == 'POST' and tail.endswith('/return-claim'):
        admission_id = tail[:-len('/return-claim')]
        return bool(admission_id) and '/' not in admission_id
    return False


def _receipt_route(method: str, path: str) -> bool:
    for kind in ('bindings', 'subagents', 'session-configs'):
        prefix = '/v1/state/' + kind
        if path == prefix:
            return method == 'GET'
        if path.startswith(prefix + '/') and len(path[len(prefix)+1:].split('/')) == 1:
            return method in ('GET', 'PUT', 'DELETE')
    prefix = '/v1/state/session-receipts'
    if path == prefix:
        return method == 'GET'
    if not path.startswith(prefix + '/'):
        return False
    parts = path[len(prefix) + 1:].split('/')
    return bool(parts[0]) and (
        len(parts) == 1 and method in ('GET', 'PUT', 'DELETE')
        or method == 'POST' and parts[1:] in (['adoption'], ['adoption', 'read']))


class PhysicalTransport:
    def __init__(self, transport, owner: Owner) -> None:
        self._transport = transport
        self.owner = owner
        self._closed = False

    def close(self) -> None:
        self._closed = True

    @property
    def base_url(self):
        return self._transport.base_url

    def request(self, method, path, *, body=None, query=None, **kwargs):
        if self._closed or getattr(self._transport, '_closed', False):
            raise StoreUnavailable('aurora backend is closed')
        fields = body if body is not None else query
        # Immutable content-addressed objects are global, authenticated by the
        # same bearer transport. They carry no profile/session mutation grant.
        if path.startswith(PATH) and HASH.fullmatch(path[len(PATH):]) is not None and method in ('GET', 'PUT'):
            return self._transport.request(method, path, body=body, query=query, **kwargs)
        if path.startswith('/v1/coordination/'):
            if isinstance(fields, dict) and all(fields.get(k) == v for k, v in self.owner.wire().items()):
                return self._transport.request(method, path, body=body, query=query, **kwargs)
        elif (method == 'GET' and path.startswith('/v1/sessions/')
                and len(path[len('/v1/sessions/'):].split('/')) == 1
                and isinstance(query, dict)
                and type(query.get('profile_name')) is str and query['profile_name']):
            # Relational runtime observations validate the returned profile
            # and exact ID; this grants no transcript or mutation route.
            return self._transport.request(method, path, query=query, **kwargs)
        elif _receipt_route(method, path):
            fields = query if method == 'GET' or method == 'DELETE' and body is None else body
            if isinstance(fields, dict) and all(fields.get(k) == v for k, v in self.owner.wire().items()):
                return self._transport.request(method, path, body=body, query=query, **kwargs)
        elif path == '/v1/usage/totals' and method == 'GET' and isinstance(query, dict):
            if all(query.get(k) == v for k, v in self.owner.wire().items()):
                return self._transport.request(method, path, query=query, **kwargs)
        elif (path.startswith('/v1/sessions/') or _fenced_admission_write(method, path)
                or path == '/v1/runtime/recover' and method == 'POST') and isinstance(body, dict):
            owner = body.get('physical_owner')
            epoch = owner.get('epoch', body.get('epoch')) if isinstance(owner, dict) else None
            if (isinstance(owner, dict) and all(owner.get(k) == v for k, v in self.owner.wire().items())
                    and type(epoch) is int and epoch > 0):
                return self._transport.request(method, path, body=body, query=query, **kwargs)
        raise CapabilityUnsupported('aurora:physical-owner-route:'+method+' '+path)
