"""Ordinary encoded state_meta operations use only their existing CP domain.

Raw authority receipts deliberately do not enter this repository. Cross-domain
reducers still use GraphSnapshot.metadata so their writes join original clocks.
"""
from __future__ import annotations

import threading
from typing import Any

from ...core.errors import PermanentStoreError, StoreUnavailable
from ...housekeeping.state_meta import StateMetaEntry
from .._worker_graph_rows import bad
from .transaction import CoordinationClient


class CPMetadata:
    def __init__(self, client: CoordinationClient, *, read_only: bool) -> None:
        self.client = client
        self.read_only = read_only
        self._lock = threading.RLock()
        self._closed = False

    def close(self) -> None:
        with self._lock:
            self._closed = True

    def _call(self, method: str, suffix: str = '', *, write: bool = False, **payload: str) -> dict[str, Any]:
        with self._lock:
            if self._closed:
                raise StoreUnavailable('Aurora coordination handle is closed')
            if write and self.read_only:
                raise PermanentStoreError('aurora store handle is read-only')
            arguments = {**payload, **self.client.owner.wire()}
            response = self.client.transport.request(
                method, '/v1/coordination/state-meta' + suffix,
                body=arguments if write else None,
                query=None if write else arguments,
                missing=lambda: StoreUnavailable('Aurora coordination API is not provisioned'),
            )
            if not isinstance(response, dict):
                raise bad()
            return response

    @staticmethod
    def _key(key: str) -> None:
        if not key:
            raise ValueError('state_meta key must be non-empty')

    def get(self, key: str) -> str | None:
        self._key(key)
        response = self._call('GET', key=key)
        if response.keys() != {'value'} or not isinstance(response['value'], (str, type(None))):
            raise bad()
        return response['value']

    def set(self, key: str, value: str) -> None:
        self._key(key)
        response = self._call('PUT', write=True, key=key, value=value)
        if response.keys() != {'ok'} or response['ok'] is not True:
            raise bad()

    def replace(self, key: str, expected: str, value: str) -> bool:
        self._key(key)
        response = self._call('POST', '/replace', write=True, key=key, expected=expected, value=value)
        if response.keys() != {'replaced'} or type(response['replaced']) is not bool:
            raise bad()
        return response['replaced']

    def list_prefix(self, prefix: str) -> tuple[StateMetaEntry, ...]:
        self._key(prefix)
        response = self._call('GET', '/prefix', prefix=prefix)
        if response.keys() != {'entries'} or not isinstance(response['entries'], list):
            raise bad()
        entries = []
        seen = set()
        for row in response['entries']:
            if (not isinstance(row, dict) or row.keys() != {'key', 'value'}
                    or not isinstance(row['key'], str) or not row['key']
                    or not isinstance(row['value'], str) or row['key'] in seen):
                raise bad()
            seen.add(row['key'])
            entries.append(StateMetaEntry(row['key'], row['value']))
        return tuple(entries)
