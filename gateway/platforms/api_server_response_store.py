"""Aurora-backed Responses API state and immutable request identities."""
from __future__ import annotations

import asyncio
import functools
import json
import threading
import time
from pathlib import Path
from typing import Any, Optional

from persistence_assembly import open_coordination_document
from persistence.core.errors import AuthorityRefusal

MAX_STORED_RESPONSES = 100
IDENTITY_RETENTION_FACTOR = 10


def _locked(method):
    @functools.wraps(method)
    def call(self, *args, **kwargs):
        with self._lock:
            return method(self, *args, **kwargs)
    return call


class ResponseStore:
    """Bodies, conversations and compact identities share a physical-home CP CAS.

    No file or in-memory fallback is used when the control plane is unavailable.
    ``db_path`` remains an owning-home hint for existing adapter call sites.
    """
    def __init__(self, max_size: int = MAX_STORED_RESPONSES, db_path: Optional[str] = None,
                 max_identities: Optional[int] = None, *, document=None):
        from hermes_constants import get_hermes_home
        if db_path == ':memory:' and document is None:
            raise ValueError('Response state requires durable Aurora storage')
        self._home = Path(db_path).parent if db_path else get_hermes_home()
        self._lock = threading.RLock()
        self._max_size, self._max_identities = max_size, max_identities
        # Adapter construction/reconnect runs on the event loop. Acquire neither
        # physical ownership nor the CP client until a routed off-loop operation.
        self._legacy_source = Path(db_path) if db_path else self._home / 'response_store.db'
        self._document_handle = document
        self._closed = False

    @property
    def _document(self):
        with self._lock:
            if self._closed:
                from persistence.core.errors import StoreUnavailable
                raise StoreUnavailable('API state store is closed')
            if self._document_handle is None:
                self._document_handle = open_coordination_document(
                    self._home, 'api.responses.v1', {'responses': {}, 'conversations': {}, 'keys': {}},
                    legacy_source=self._legacy_source)
                try:
                    now, terminal = time.time(), self._terminal()
                    self._document_handle.run(lambda state: self._evict(state, terminal, now))
                except BaseException:
                    self._document_handle.close()
                    self._document_handle = None
                    raise
            return self._document_handle

    def atomically(self, fn, /, *args, **kwargs):
        """Serialize a local callback; each mutation additionally has cross-process CAS."""
        with self._lock:
            return fn(*args, **kwargs)

    async def off_loop(self, fn, /, *args, **kwargs):
        return await asyncio.to_thread(self.atomically, fn, *args, **kwargs)

    def _terminal(self) -> set[str]:
        pending = self._document.run(lambda s: [r['admission'] for r in s['keys'].values()
            if r.get('admission') and r.get('settled_at') is None], write=False)
        if not pending:
            return set()
        from persistence import STORE_FAILURES
        from persistence_assembly import open_persistence_reader
        try:
            with open_persistence_reader(self._home) as canon:
                return set(canon.admissions.terminal_ids(pending))
        except STORE_FAILURES:
            # An unreadable canonical admission is not evidence of settlement.
            return set()

    def _settle(self, state, terminal, now):
        from gateway.platforms.api_server_response_identity import durable_response_id
        for key, row in state['keys'].items():
            if row.get('settled_at') is None and row.get('admission') in terminal:
                row.update(settled_at=now, response_id=row.get('response_id') or durable_response_id(key))

    @staticmethod
    def _forget(state, keys):
        for key in keys:
            state['keys'].pop(key, None)
            state['responses'].pop(key, None)

    def _evict(self, state, terminal, now):
        bodies = state['responses']
        excess = len(bodies) - self._max_size
        for key in sorted(bodies, key=lambda k: bodies[k]['accessed_at'])[:max(0, excess)]:
            del bodies[key]
            state['conversations'] = {name: rid for name, rid in state['conversations'].items() if rid != key}
        self._settle(state, terminal, now)
        settled = [k for k, r in state['keys'].items() if r.get('settled_at') is not None]
        bound = self._max_identities or IDENTITY_RETENTION_FACTOR * self._max_size
        expired = sorted(settled, key=lambda k: state['keys'][k]['settled_at'])[:max(0, len(settled) - bound)]
        self._forget(state, expired)

    @_locked
    def get(self, response_id: str) -> Optional[dict[str, Any]]:
        now = time.time()
        def reduce(state):
            row = state['responses'].get(response_id)
            if row is None:
                return None
            row['accessed_at'] = now
            return row['data']
        return self._document.run(reduce)

    def _put_state(self, state, response_id, encoded, terminal, now):
        if not response_id.startswith('idem:') or response_id not in state['responses']:
            state['responses'][response_id] = {'data': encoded, 'accessed_at': now}
        row = state['keys'].get(response_id)
        stored = state['responses'][response_id]['data']
        if row is not None and row.get('settled_at') is None and stored.get('response') is not None:
            response = stored['response']
            row.update(settled_at=now, response_id=response.get('id') if isinstance(response, dict) else None)
        self._evict(state, terminal, now)

    @_locked
    def put(self, response_id: str, data: dict[str, Any]) -> None:
        now, terminal = time.time(), self._terminal()
        encoded = json.loads(json.dumps(data, default=str))
        self._document.run(lambda state: self._put_state(state, response_id, encoded, terminal, now))

    @_locked
    def publish_response(self, snapshot, replay_record, conversation, terminal_replay, *, settled_key=None):
        """Publish the body, conditional pointer and replay in one cross-process CAS.

        The reducer rechecks the pointer after a definitive CAS conflict. A local
        store lock alone cannot protect it from another gateway's terminal replay.
        """
        now, terminal = time.time(), self._terminal()
        snapshot = None if snapshot is None else (snapshot[0], json.loads(json.dumps(snapshot[1], default=str)))
        replay_record = None if replay_record is None else (replay_record[0], json.loads(json.dumps(replay_record[1], default=str)))
        def reduce(state):
            if settled_key is not None:
                existing = state['responses'].get(settled_key)
                if existing is not None and existing['data'].get('response') is not None:
                    return False
            if snapshot is not None:
                response_id, data = snapshot
                advance = conversation and (not terminal_replay or state['conversations'].get(conversation) in (None, response_id))
                self._put_state(state, response_id, data, terminal, now)
                if advance:
                    state['conversations'][conversation] = response_id
            if replay_record is not None:
                self._put_state(state, replay_record[0], replay_record[1], terminal, now)
            return True
        return self._document.run(reduce)

    @_locked
    def bind_request_key(self, key: str, fingerprint: str, *, model=None) -> bool:
        now = int(time.time())
        def reduce(state):
            row = state['keys'].setdefault(key, {'fingerprint': fingerprint, 'created_at': now,
                'model': model, 'settled_at': None, 'response_id': None, 'output_order': {}})
            return row['fingerprint'] == fingerprint
        return self._document.run(reduce)

    @_locked
    def request_model(self, key: str, fallback):
        def reduce(state):
            row = state['keys'].get(key)
            if row is None:
                return fallback
            if row.get('model') is None:
                row['model'] = fallback
            return row['model']
        return self._document.run(reduce)

    @_locked
    def output_index(self, key: str, item_id: str) -> int:
        def reduce(state):
            row = state['keys'].get(key)
            if row is None:
                raise AuthorityRefusal('admission_conflict')
            order = row['output_order']
            if item_id not in order:
                order[item_id] = max(order.values(), default=-1) + 1
            return order[item_id]
        return self._document.run(reduce)

    @_locked
    def order_output(self, key: str, items):
        return sorted(items, key=lambda item: self.output_index(key, item['id']))

    @_locked
    def request_created_at(self, key: str) -> Optional[int]:
        return self._document.run(lambda s: s['keys'].get(key, {}).get('created_at'), write=False)

    @_locked
    def request_key_matches(self, key: str, fingerprint: str) -> bool:
        return self._document.run(lambda s: key not in s['keys'] or s['keys'][key]['fingerprint'] == fingerprint,
                                  write=False)

    @_locked
    def request_admission(self, key: str) -> Optional[str]:
        return self._document.run(lambda s: s['keys'].get(key, {}).get('admission'), write=False)

    @_locked
    def bind_request_admission(self, key: str, admission_id: str) -> None:
        def reduce(state):
            row = state['keys'].get(key)
            if row is None or row.get('admission', admission_id) != admission_id:
                raise AuthorityRefusal('admission_conflict')
            row['admission'] = admission_id
        self._document.run(reduce)

    @_locked
    def forget_unadmitted_request(self, key: str) -> None:
        def reduce(state):
            if key in state['keys'] and not state['keys'][key].get('admission'):
                del state['keys'][key]
        self._document.run(reduce)

    @_locked
    def delete(self, response_id: str) -> bool:
        now, terminal = time.time(), self._terminal()
        def reduce(state):
            existed = state['responses'].pop(response_id, None) is not None
            state['conversations'] = {n: r for n, r in state['conversations'].items() if r != response_id}
            self._settle(state, terminal, now)
            keys = [k for k, r in state['keys'].items()
                    if r.get('settled_at') is not None and r.get('response_id') == response_id]
            self._forget(state, keys)
            return existed or bool(keys)
        return self._document.run(reduce)

    @_locked
    def get_conversation(self, name: str) -> Optional[str]:
        return self._document.run(lambda s: s['conversations'].get(name), write=False)

    @_locked
    def set_conversation(self, name: str, response_id: str) -> None:
        def reduce(state):
            state['conversations'][name] = response_id
        self._document.run(reduce)

    @_locked
    def close(self) -> None:
        with self._lock:
            self._closed = True
            if self._document_handle is not None:
                self._document_handle.close()

    @_locked
    def __len__(self) -> int:
        return self._document.run(lambda s: len(s['responses']), write=False)