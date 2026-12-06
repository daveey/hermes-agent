"""Original physical session stamp and raw state_meta lineage predicates.

A single CP statement supplies the snapshot. No binding-target projection, scan
of another receipt, JSONB normalization or follow-up HTTP read is authority.
"""
from __future__ import annotations

import json
from dataclasses import dataclass

from ...authority.bindings import BindingMarks
from ...core.identity import SessionId
from ...sqlite.conversation._store.local import POLICY_PREFIX
from ...sqlite.conversation._store.local_migration import LEGACY_PREFIX
from .._worker_graph_rows import bad
from .transaction import CoordinationClient


@dataclass(frozen=True)
class LineageObservation:
    chat_id: str | None
    receipts: dict[str, str | None]

    @classmethod
    def decode(cls, value) -> LineageObservation:
        if not isinstance(value, dict) or value.keys() != {'session', 'receipts'}:
            raise bad()
        row, receipts = value['session'], value['receipts']
        if row is not None and (not isinstance(row, dict) or row.keys() != {'chat_id'}
                or not isinstance(row['chat_id'], (str, type(None)))):
            raise bad()
        if not isinstance(receipts, list) or len(receipts) > 10000:
            raise bad()
        saved = {}
        for receipt in receipts:
            if (not isinstance(receipt, dict) or receipt.keys() != {'key', 'value'}
                    or not isinstance(receipt['key'], str)
                    or not isinstance(receipt['value'], (str, type(None)))
                    or receipt['key'] in saved):
                raise bad()
            saved[receipt['key']] = receipt['value']
        return cls(row['chat_id'] if row is not None else None, saved)

    def _lineage(self, owner: str):
        try:
            return json.loads(self.receipts.get(POLICY_PREFIX+owner)).get('lineage')
        except (ValueError, TypeError, AttributeError):
            return None

    def owner(self, session_id: str) -> SessionId:
        owner = self.chat_id
        if not owner or owner == session_id:
            return SessionId(session_id)
        lineage = self._lineage(owner)
        return SessionId(owner if isinstance(lineage, list) and session_id in lineage else session_id)

    def conversation_ids(self, session_id: str) -> list[SessionId]:
        owner = self.owner(session_id)
        lineage = self._lineage(owner)
        if not isinstance(lineage, list):
            return [SessionId(session_id)]
        return [SessionId(sid) for sid in dict.fromkeys([owner, *(s for s in lineage if isinstance(s, str))])]

    def marks(self, session_id: str, lineage_of: str | None) -> BindingMarks:
        policy = POLICY_PREFIX+session_id in self.receipts
        legacy = LEGACY_PREFIX+session_id in self.receipts
        owner = self.owner(lineage_of) if lineage_of is not None and (policy or legacy) else None
        return BindingMarks(policy=policy, legacy=legacy, lineage_owner=owner)


def observe(client: CoordinationClient, session_id: str | None, *, marks_session_id: str | None = None) -> LineageObservation:
    return LineageObservation.decode(client.call('runtime/sessions/lineage/read',
        session_id=session_id, marks_session_id=marks_session_id))
