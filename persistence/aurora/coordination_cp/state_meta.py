"""Legacy JSON-string metadata namespace over a coherent CP graph snapshot.

The metadata wire value is already decoded once. Raw authority receipts live
in a different snapshot and are never substituted for this public repository.
"""
from __future__ import annotations

from ...housekeeping.state_meta import StateMetaEntry
from .transaction import GraphSnapshot, GraphTransaction


class CPStateMeta:
    def __init__(self, transaction: GraphTransaction) -> None:
        self._transaction = transaction

    @staticmethod
    def _key(key: str) -> None:
        if not key:
            raise ValueError('state_meta key must be non-empty')

    def get(self, key: str) -> str | None:
        self._key(key)

        def read(state: GraphSnapshot) -> str | None:
            return next((row['value'] for row in state.metadata['entries'] if row['key'] == key), None)

        return self._transaction.run(read, write=False)

    def set(self, key: str, value: str) -> None:
        self._key(key)

        def update(state: GraphSnapshot) -> None:
            for row in state.metadata['entries']:
                if row['key'] == key:
                    row['value'] = value
                    return
            state.metadata['entries'].append({'key': key, 'value': value})

        self._transaction.run(update, write=True)

    def replace(self, key: str, expected: str, value: str) -> bool:
        self._key(key)

        def update(state: GraphSnapshot) -> bool:
            for row in state.metadata['entries']:
                if row['key'] == key:
                    if row['value'] != expected:
                        return False
                    row['value'] = value
                    return True
            return False

        return self._transaction.run(update, write=True)

    def list_prefix(self, prefix: str) -> tuple[StateMetaEntry, ...]:
        self._key(prefix)
        # SQLite LIKE is ASCII case-insensitive, but not Unicode case-folded.
        # %, _ and backslash in the public prefix are literal characters.
        folded = _like_prefix(prefix)

        def read(state: GraphSnapshot) -> tuple[StateMetaEntry, ...]:
            return tuple(StateMetaEntry(row['key'], row['value']) for row in state.metadata['entries']
                         if _like_prefix(row['key']).startswith(folded))

        return self._transaction.run(read, write=False)


def _like_prefix(value: str) -> str:
    return value.translate(str.maketrans('ABCDEFGHIJKLMNOPQRSTUVWXYZ', 'abcdefghijklmnopqrstuvwxyz'))
