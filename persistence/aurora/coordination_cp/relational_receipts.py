"""Per-session relational receipt configuration, separate from execution leases.

No whole-home graph, local SQLite, inferred policy or execution replay. Callers
must not retry writes after an unknown acknowledgement; read back explicitly.
This adapter is additive until the complete binding lifecycle selects it.
"""
from __future__ import annotations

import json

from ...core.errors import PermanentStoreError
from .._transport import quote
from .._session_configs import SessionConfigs

PREFIX = '/v1/state/session-receipts'


class RelationalReceipts:
    def __init__(self, transport, owner):
        self.transport, self.owner = transport, owner
        self.configs = SessionConfigs(transport, owner)

    @staticmethod
    def _raw(result):
        if (not isinstance(result, dict) or result.keys() != {'receipt'}
                or not isinstance(result['receipt'], str) or not result['receipt']):
            raise PermanentStoreError('Invalid relational receipt observation')
        return result['receipt']

    def read_raw(self, session_id: str) -> str | None:
        result = self.transport.request('GET', PREFIX + '/' + quote(session_id), query=self.owner.wire())
        return None if result is None else self._raw(result)

    def read(self, session_id: str) -> str | None:
        raw = self.read_raw(session_id)
        return None if raw is None else self.configs.decode_receipt(raw)

    def adoption_read(self, session_id: str, *, epoch: int, typed_epoch: bool = False):
        body: dict[str, object] = {**self.owner.wire(), 'epoch': epoch}
        if typed_epoch:
            body['typed_epoch'] = True
        result = self.transport.request('POST', PREFIX + '/' + quote(session_id) + '/adoption/read', body=body)
        if isinstance(result, dict) and isinstance(result.get('source'), dict):
            result = {**result, 'source': {**result['source'], 'receipt': self.configs.decode_receipt(result['source']['receipt'])}}
        return result

    def adopt(
        self,
        session_id: str,
        *,
        epoch: int,
        receipt: str,
        expected_receipt: str,
        expected_cut: str,
        typed_epoch: bool = False,
    ):
        stored_expected = self._expected(session_id, expected_receipt)
        body: dict[str, object] = {
            **self.owner.wire(), 'epoch': epoch,
            'receipt': self._adoption_receipt(receipt, expected_receipt, stored_expected),
            'expected_receipt': stored_expected, 'expected_cut': expected_cut,
        }
        if typed_epoch:
            body['typed_epoch'] = True
        result = self.transport.request('POST', PREFIX + '/' + quote(session_id) + '/adoption', body=body)
        if isinstance(result, dict) and isinstance(result.get('receipt'), str):
            result = {**result, 'receipt': self.configs.decode_receipt(result['receipt'])}
        return result

    @staticmethod
    def _adoption_receipt(raw, expected, stored_expected):
        # Adoption may change lineage/target, never the frozen policy's stored
        # representation. In particular it must not migrate an inline config.
        if stored_expected == expected:
            return raw
        proposed = json.loads(raw)
        observed = json.loads(expected)
        stored = json.loads(stored_expected)
        if proposed.get('policy') == observed.get('policy'):
            proposed['policy'] = stored['policy']
        return json.dumps(proposed, ensure_ascii=False, sort_keys=True, separators=(',', ':'))

    def _expected(self, session_id, raw):
        if raw is None or 'config_json' not in raw:
            return raw
        result = self.transport.request('GET', PREFIX + '/' + quote(session_id), query=self.owner.wire())
        if result is not None:
            stored = self._raw(result)
            if self.configs.decode_receipt(stored) == raw:
                return stored
        return raw

    def publish(self, session_id: str, receipt: str, *, expected_receipt: str | None = None) -> bool:
        stored = self.configs.encode_receipt(receipt)
        body = {**self.owner.wire(), 'receipt': stored, 'expected_receipt': self._expected(session_id, expected_receipt)}
        result = self.transport.request('PUT', PREFIX + '/' + quote(session_id), body=body)
        if (not isinstance(result, dict) or result.keys() != {'receipt', 'created'}
                or result['receipt'] != stored or type(result['created']) is not bool):
            raise PermanentStoreError('Invalid relational receipt publication acknowledgement')
        return result['created']

    def delete(self, session_id: str, *, expected_receipt: str) -> bool:
        result = self.transport.request('DELETE', PREFIX + '/' + quote(session_id),
            body={**self.owner.wire(), 'expected_receipt': self._expected(session_id, expected_receipt)})
        if (not isinstance(result, dict) or result.keys() != {'deleted'}
                or type(result['deleted']) is not bool):
            raise PermanentStoreError('Invalid relational receipt deletion acknowledgement')
        return result['deleted']

    def page(self, *, after: str | None = None, limit: int = 50) -> tuple[list[tuple[str, str]], str | None]:
        query = {**self.owner.wire(), 'limit': limit}
        if after is not None:
            query['after'] = after
        result = self.transport.request('GET', PREFIX, query=query)
        if (not isinstance(result, dict) or result.keys() != {'items', 'next_cursor'}
                or not isinstance(result['items'], list) or len(result['items']) > limit):
            raise PermanentStoreError('Invalid relational receipt page')
        items = []
        previous = after or ''
        for row in result['items']:
            if (not isinstance(row, dict) or row.keys() != {'session_id', 'receipt'}
                    or not isinstance(row['session_id'], str) or row['session_id'] <= previous
                    or not isinstance(row['receipt'], str) or not row['receipt']):
                raise PermanentStoreError('Invalid relational receipt page row')
            previous = row['session_id']
            items.append((previous, self.configs.decode_receipt(row['receipt'])))
        cursor = result['next_cursor']
        if cursor is not None and (not items or cursor != previous or len(items) != limit):
            raise PermanentStoreError('Invalid relational receipt page cursor')
        return items, cursor
