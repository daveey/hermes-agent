"""Fresh server-validated reads; retained JSON is never a stale-error fallback.

One transport owns the bounded cache. Every hit requires a new authenticated
server observation. Mutable callers receive detached values, not cache storage.
"""
from __future__ import annotations

from collections import OrderedDict
import json
import threading

from ...core.errors import PersistenceError, StoreUnavailable
from .._worker_graph_rows import bad

ROOT = '/v1/coordination/runtime/'
ROUTES = {
    ROOT + 'sessions/original-cells/records/read': ROOT + 'sessions/original-cells/records/conditional/read',
    ROOT + 'sessions/original-cells/records/hydrated/read': ROOT + 'sessions/original-cells/records/hydrated/conditional/read',
    ROOT + 'latest': ROOT + 'latest/conditional/read',
}


class ConditionalObservations:
    """An LRU of immutable JSON bytes, scoped to this exact transport lifetime."""

    def __init__(self, *, max_items=128, max_bytes=16 * 1024 * 1024):
        self._entries = OrderedDict()
        self._bytes = 0
        self._lock = threading.Lock()
        self._max_items = max_items
        self._max_bytes = max_bytes
        self._closed = False

    def close(self):
        with self._lock:
            self._closed = True
            self._entries.clear()
            self._bytes = 0

    def _drop(self, key):
        entry = self._entries.pop(key, None)
        if entry is not None:
            self._bytes -= len(entry[1]) + len(key)

    def read(self, send, path, body, kwargs, missing, identity):
        key = json.dumps([identity, path, body, kwargs], sort_keys=True, separators=(',', ':'), ensure_ascii=True)
        with self._lock:
            if self._closed:
                raise StoreUnavailable('aurora backend is closed')
            before = self._entries.get(key)
        token = before[0] if before is not None else None
        try:
            value = send('POST', ROUTES[path], body={**body, 'token': token}, **kwargs,
                         missing=lambda: StoreUnavailable('Conditional observation API is not provisioned'))
        except PersistenceError as exc:
            with self._lock:
                self._drop(key)
            if isinstance(exc, StoreUnavailable) and getattr(exc.__cause__, 'status', None) == 404:
                return send('POST', path, body=body, missing=missing, **kwargs)
            raise
        try:
            return self._decode(key, before, value)
        except PersistenceError:
            with self._lock:
                self._drop(key)
            raise
        except (TypeError, ValueError) as exc:
            with self._lock:
                self._drop(key)
            raise bad() from exc

    def _decode(self, key, before, value):
        if (type(value) is not dict or type(value.get('not_modified')) is not bool
                or type(value.get('token')) is not str or not 1 <= len(value['token']) <= 64):
            raise bad()
        if value['not_modified']:
            if (value.keys() != {'not_modified', 'token'} or before is None
                    or value['token'] != before[0]):
                raise bad()
            raw = before[1]
        else:
            if value.keys() != {'not_modified', 'token', 'value'} or type(value['value']) is not dict:
                raise bad()
            raw = json.dumps(value['value'], ensure_ascii=True, separators=(',', ':'), allow_nan=False).encode('ascii')
        size = len(key) + len(raw)
        with self._lock:
            self._drop(key)
            if not self._closed and size <= self._max_bytes and self._max_items > 0:
                self._entries[key] = (value['token'], raw)
                self._bytes += size
                while len(self._entries) > self._max_items or self._bytes > self._max_bytes:
                    self._drop(next(iter(self._entries)))
        return json.loads(raw)
