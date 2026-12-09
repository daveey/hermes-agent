"""Owner-scoped JSON document CAS for auxiliary API state.

Only definitive revision/CAS conflicts recompute a pure reducer. An unknown
publication outcome escapes: it is never permission to admit the work again.
"""
from __future__ import annotations

import copy
import json
import threading
from pathlib import Path
from typing import Any, Callable, TypeVar

from persistence.core.errors import AuthorityRefusal, PermanentStoreError, StoreUnavailable
from persistence.aurora._transport import AuroraTransport
from .metadata import CPMetadata
from .transaction import CONFLICT_ATTEMPTS, CoordinationClient, Owner, retry_conflict

T = TypeVar('T')


class CPDocument:
    def __init__(self, home: Path, key: str, initial: dict[str, Any], *, legacy_source: Path | None = None) -> None:
        from hermes_constants import get_default_hermes_root
        from persistence_assembly import profile_scope

        scope = profile_scope(home=home)
        owner = Owner.existing(get_default_hermes_root(home=scope.profile_dir), scope)
        self.client = CoordinationClient(AuroraTransport(), owner)
        self.meta = CPMetadata(self.client, read_only=False)
        self.key = key
        self.initial = initial
        self.legacy_source = legacy_source
        self._lock = threading.RLock()
        self._closed = False

    def _bootstrap(self) -> str:
        """Insert an absent key under the metadata revision, never unconditional PUT."""
        for attempt in range(CONFLICT_ATTEMPTS):
            snapshot = self.client.call('state-meta/snapshot/read')
            revision, entries = snapshot.get('revision'), snapshot.get('entries')
            if type(revision) is not int or revision < 0 or not isinstance(entries, list):
                raise PermanentStoreError('Invalid metadata snapshot')
            seen = set()
            for entry in entries:
                if (not isinstance(entry, dict) or entry.keys() != {'key', 'value'}
                        or not isinstance(entry['key'], str) or not isinstance(entry['value'], str)
                        or entry['key'] in seen):
                    raise PermanentStoreError('Invalid metadata entry')
                seen.add(entry['key'])
            existing = next((row['value'] for row in entries if row['key'] == self.key), None)
            if existing is not None:
                return existing
            value = json.dumps({'revision': 0, 'data': self.initial}, ensure_ascii=True, allow_nan=False)
            try:
                ack = self.client.call('state-meta/snapshot/replace', expected_revision=revision,
                                       entries=[*entries, {'key': self.key, 'value': value}])
            except AuthorityRefusal as exc:
                if retry_conflict(exc, attempt):
                    continue
                raise
            if ack != {'revision': revision + 1}:
                raise PermanentStoreError('Invalid metadata publication acknowledgement')
            return value
        raise StoreUnavailable('Metadata initialization contention')

    def run(self, reducer: Callable[[dict[str, Any]], T], *, write: bool = True) -> T:
        with self._lock:
            if self._closed:
                raise StoreUnavailable('API state store is closed')
            for _ in range(CONFLICT_ATTEMPTS):
                raw = self.meta.get(self.key)
                if raw is None:
                    self._refuse_unmigrated_source()
                    if not write:
                        return copy.deepcopy(reducer(copy.deepcopy(self.initial)))
                    raw = self._bootstrap()
                try:
                    envelope = json.loads(raw)
                    revision, state = envelope['revision'], envelope['data']
                    if type(revision) is not int or revision < 0 or not isinstance(state, dict):
                        raise ValueError('Invalid document shape')
                except (KeyError, TypeError, ValueError) as exc:
                    raise PermanentStoreError('Invalid API state document') from exc
                before = copy.deepcopy(state)
                result = reducer(state)
                if not write or state == before:
                    return copy.deepcopy(result)
                value = json.dumps({'revision': revision + 1, 'data': state}, ensure_ascii=True, allow_nan=False)
                if self.meta.replace(self.key, raw, value):
                    return copy.deepcopy(result)
            raise StoreUnavailable('API state document contention')

    def close(self) -> None:
        with self._lock:
            self._closed = True
            self.meta.close()
            self.client.transport.close()
    def _refuse_unmigrated_source(self) -> None:
        if self.legacy_source is None:
            return
        # Missing main bytes do not prove that the retired generation is empty.
        # WAL/rollback state and even an unresolved SHM marker retain custody;
        # only the explicit offline migration may settle that generation.
        for suffix in ('', '-wal', '-shm', '-journal'):
            source = self.legacy_source.with_name(self.legacy_source.name + suffix)
            try:
                source.lstat()
            except FileNotFoundError:
                continue
            except OSError as exc:
                raise StoreUnavailable('Legacy API source custody is unavailable') from exc
            raise StoreUnavailable('Legacy API state requires explicit migration before Aurora admission')
