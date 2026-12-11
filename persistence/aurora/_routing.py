"""Gateway route bindings on the typed current-state binding table."""
from __future__ import annotations

import hashlib
import json

from ._state import StateRows


class AuroraRouting:
    def __init__(self, ctx, ancillary):
        self._ctx, self._ancillary = ctx, ancillary
        self._rows = StateRows(ctx, 'bindings')

    def __getattr__(self, name):
        return getattr(self._ancillary, name)

    @staticmethod
    def _key(scope, key):
        return 'route-' + hashlib.sha256(json.dumps([scope, key]).encode()).hexdigest()

    def upsert_routing_entry(self, session_key, entry_json, *, routing_scope=''):
        if not session_key or not entry_json:
            return
        entry = json.loads(entry_json)
        self._rows.put(self._key(routing_scope, session_key), worker_id='gateway', session_id=entry['session_id'],
            metadata={'routing_scope': routing_scope, 'session_key': session_key, 'entry_json': entry_json}, ttl_seconds=2592000)

    def load_routing_entries(self, *, routing_scope=''):
        return {row['metadata']['session_key']: row['metadata']['entry_json'] for row in self._rows.list()
                if row['metadata'].get('routing_scope') == routing_scope and 'entry_json' in row['metadata']}

    def replace_routing_entries(self, entries, *, routing_scope=''):
        for key in self.load_routing_entries(routing_scope=routing_scope):
            if key not in entries:
                self._rows.delete(self._key(routing_scope, key))
        for key, raw in entries.items():
            self.upsert_routing_entry(key, raw, routing_scope=routing_scope)
        return set()

    def routing_entry_for_session(self, session_id):
        for row in self._rows.list():
            if row['session_id'] == session_id and 'entry_json' in row['metadata']:
                return json.loads(row['metadata']['entry_json'])
        return None
