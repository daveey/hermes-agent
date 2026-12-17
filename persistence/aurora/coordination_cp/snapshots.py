"""Verified immutable snapshot I/O; cache bytes, never caller-owned objects.

The API hashes canonical JSON, including the quotes around a frozen JSON string.
A successful PUT acknowledges persisted round-trip verification on CP. Snapshot
publication precedes receipt publication; uncertain writes are never replayed.
"""
from __future__ import annotations

import hashlib
import json
import re
import threading
from collections import OrderedDict

from ...core.errors import NotFound, StoreUnavailable

MAX_SNAPSHOT_BYTES = 8 * 1024 * 1024
CACHE_BYTES = 32 * 1024 * 1024
HASH = re.compile('[0-9a-f]{64}')
PATH = '/v1/coordination/config-snapshots/'


def canonical(value) -> bytes:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':'),
                      allow_nan=False).encode('utf-8')


def digest(value) -> str:
    return hashlib.sha256(canonical(value)).hexdigest()


class Snapshots:
    def __init__(self, transport) -> None:
        self.transport = transport
        self._cache = OrderedDict()
        self._bytes = 0
        self._lock = threading.RLock()

    def _remember(self, key, encoded):
        if key in self._cache:
            self._cache.move_to_end(key)
            return
        self._cache[key] = encoded
        self._bytes += len(encoded)
        while self._bytes > CACHE_BYTES:
            _, old = self._cache.popitem(last=False)
            self._bytes -= len(old)

    def _verified(self, key, response):
        try:
            if (not isinstance(response, dict) or response.get('config_hash') != key
                    or 'payload' not in response or type(response.get('byte_size')) is not int):
                raise ValueError('snapshot shape')
            encoded = canonical(response['payload'])
            if (len(encoded) > MAX_SNAPSHOT_BYTES or len(encoded) != response['byte_size']
                    or hashlib.sha256(encoded).hexdigest() != key):
                raise ValueError('snapshot integrity')
        except (TypeError, ValueError, UnicodeError, OverflowError, RecursionError) as exc:
            raise StoreUnavailable('Invalid immutable Aurora snapshot') from exc
        self._remember(key, encoded)
        return json.loads(encoded)

    def put(self, payload):
        try:
            encoded = canonical(payload)
            if len(encoded) > MAX_SNAPSHOT_BYTES:
                raise ValueError('snapshot exceeds byte budget')
            key = hashlib.sha256(encoded).hexdigest()
        except (TypeError, ValueError, UnicodeError, OverflowError, RecursionError) as exc:
            raise StoreUnavailable('Unsupported immutable Aurora snapshot') from exc
        with self._lock:
            if key not in self._cache:
                response = self.transport.request('PUT', PATH + key, body={'payload': payload},
                    missing=lambda: StoreUnavailable('Aurora snapshot API is not provisioned'))
                self._verified(key, response)
            else:
                self._cache.move_to_end(key)
        return key

    def get(self, key):
        if not isinstance(key, str) or HASH.fullmatch(key) is None:
            raise StoreUnavailable('Invalid Aurora snapshot hash')
        with self._lock:
            if key in self._cache:
                self._cache.move_to_end(key)
                return json.loads(self._cache[key])
            response = self.transport.request('GET', PATH + key,
                missing=lambda: StoreUnavailable('Aurora snapshot is unavailable'))
            return self._verified(key, response)

    def get_if_present(self, key):
        """Return verified payload, or None strictly on HTTP 404 (snapshot absent).

        Transport failures (5xx, timeouts, network errors) and corrupt payloads
        still raise StoreUnavailable.
        """
        if not isinstance(key, str) or HASH.fullmatch(key) is None:
            raise StoreUnavailable('Invalid Aurora snapshot hash')
        with self._lock:
            if key in self._cache:
                self._cache.move_to_end(key)
                return json.loads(self._cache[key])
            try:
                response = self.transport.request('GET', PATH + key,
                    missing=lambda: _AbsentSnapshot(key))
            except _AbsentSnapshot:
                return None
            return self._verified(key, response)


class _AbsentSnapshot(NotFound):
    def __init__(self, key: str) -> None:
        super().__init__('config_snapshot', key)
