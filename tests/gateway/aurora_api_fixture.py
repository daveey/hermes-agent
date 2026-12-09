"""Isolated CP-document stand-in for gateway unit tests.

Persistence/CAS wire and unknown-outcome tests live in test_api_aurora_stores;
this fixture keeps unrelated HTTP adapter tests offline, not SQLite-backed.
"""
import copy
import threading

from persistence.core.errors import StoreUnavailable


class MemoryDocument:
    def __init__(self, backing):
        self.backing = backing
        self.closed = False

    def run(self, reducer, *, write=True):
        if self.closed:
            raise StoreUnavailable('API state store is closed')
        with self.backing['lock']:
            state = copy.deepcopy(self.backing['state'])
            result = reducer(state)
            if write:
                self.backing['state'] = state
            return copy.deepcopy(result)

    def close(self):
        self.closed = True


def install(monkeypatch):
    from gateway.platforms import api_server_response_store, api_server_run_idempotency
    backing = {}
    def factory(home, key, initial, **kwargs):
        identity = (str(home.resolve()), key)
        shared = backing.setdefault(identity, {'lock': threading.RLock(), 'state': copy.deepcopy(initial)})
        return MemoryDocument(shared)
    monkeypatch.setattr(api_server_response_store, 'open_coordination_document', factory)
    monkeypatch.setattr(api_server_run_idempotency, 'open_coordination_document', factory)
