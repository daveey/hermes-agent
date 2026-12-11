"""Owner-scoped access to the Control Plane's existing current-state rows."""
from __future__ import annotations

from ..core.errors import PermanentStoreError
from ._transport import quote


class StateRows:
    def __init__(self, ctx, kind):
        self.ctx, self.kind = ctx, kind
        self.owner = ctx.runtime_scope or ctx.coordination_owner
        if self.owner is None:
            raise PermanentStoreError('Current state requires an existing install identity')
        self.path = '/v1/state/' + kind

    def get(self, key):
        return self.ctx.transport.request('GET', self.path + '/' + quote(key), query=self.owner.wire())

    def put(self, key, **body):
        self.ctx.require_writable()
        return self.ctx.transport.request('PUT', self.path + '/' + quote(key), body={**self.owner.wire(), **body})

    def delete(self, key):
        self.ctx.require_writable()
        return self.ctx.transport.request('DELETE', self.path + '/' + quote(key), query=self.owner.wire())

    def list(self):
        result, after = [], None
        while True:
            page = self.ctx.transport.request('GET', self.path,
                query={**self.owner.wire(), 'limit': 100, **({'after': after} if after else {})})
            if not isinstance(page, dict) or not isinstance(page.get('items'), list):
                raise PermanentStoreError('Invalid current-state page')
            result.extend(page['items'])
            cursor = page.get('next_cursor')
            if cursor is None:
                return result
            if not isinstance(cursor, str) or cursor <= (after or ''):
                raise PermanentStoreError('Invalid current-state cursor')
            after = cursor
