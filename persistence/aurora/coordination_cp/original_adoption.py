"""One detached, source-exact adoption observation, never a later write grant."""
from __future__ import annotations

import json

from persistence.authority.receipt_codec import binding_record, receipt_of, with_adopted_compression
from .._worker_graph_rows import bad
from .original_cells import OriginalObservation, scalar

_COLUMNS = frozenset({'id', 'parent_session_id', 'end_reason', 'model_config', 'source',
    'created_source', 'session_key', 'ended_at', 'started_at', 'last_activity_at'})


class AdoptionObservation:
    def __init__(self, value):
        if type(value) is not dict or value.keys() != {'sessions', 'messages', 'receipts', 'routing'}:
            raise bad()
        if type(value['sessions']) is not list or len(value['sessions']) > 10000:
            raise bad()
        self.identities = {}
        sessions = []
        for row in value['sessions']:
            if type(row) is not dict or row.keys() != _COLUMNS | {'chat_id', 'user_id'}:
                raise bad()
            identity = {key: scalar(row[key]) for key in ('id', 'chat_id', 'user_id', 'session_key')}
            if any(item is not None and type(item) is not str for item in identity.values()):
                raise bad()
            self.identities[identity['id']] = identity
            sessions.append({key: cell for key, cell in row.items() if key in _COLUMNS})
        self.original = OriginalObservation(dict(sessions=sessions, messages=value['messages'], receipts=value['receipts']))
        if type(value['routing']) is not list or len(value['routing']) > 10000:
            raise bad()
        self.routing = {}
        for row in value['routing']:
            if (type(row) is not dict or row.keys() != {'scope', 'session_key', 'entry_json'}
                    or any(type(cell) is not str for cell in row.values())
                    or (row['scope'], row['session_key']) in self.routing):
                raise bad()
            self.routing[row['scope'], row['session_key']] = row['entry_json']

    def adoptable(self, receipt):
        receipt = receipt_of(receipt)
        try:
            tip = receipt['entry']['session_id']
            seen = {*receipt.get('lineage', [receipt['session_id']]), tip}
            current, children = tip, []
            while (child := self.original.cut.step(current)) is not None:
                if child in seen:
                    return None
                seen.add(child)
                children.append(child)
                current = child
            if not children:
                return None
            expected = (receipt['route'], receipt['session_id'], receipt['principal_id'])
            for child in children:
                row = self.identities[child]
                if (row['session_key'], row['chat_id'], row['user_id']) != expected:
                    return None
            raw = self.routing.get(('', receipt['route']))
            routed = json.loads(raw) if raw is not None else None
            return (children, routed) if routed is not None and routed['session_id'] == tip else None
        except (KeyError, TypeError, ValueError, RecursionError) as exc:
            raise bad() from exc

    def restorable(self, receipt):
        candidate = self.adoptable(receipt)
        raw = receipt_of(receipt)
        if candidate is not None:
            raw = with_adopted_compression(raw, candidate[0])
        self.original.validate(binding_record(raw))
        return binding_record(raw)


def observe(client, session_id):
    return AdoptionObservation(client.call('runtime/sessions/original-cells/adoption/read', session_id=session_id))
