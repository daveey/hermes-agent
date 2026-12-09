"""Durable document oracle for historical daemon restart fixtures, not a CP server.

These tests qualify API reducer/replay behavior across process loss. The real
Aurora metadata wire is separately exercised by test_api_aurora_stores. No
production path imports this file or selects this filesystem storage.
"""
import copy
import fcntl
import hashlib
import json
import os
import tempfile

from persistence.core.errors import StoreUnavailable


class FileDocument:
    def __init__(self, home, key, initial):
        directory = home / 'test-api-documents'
        directory.mkdir(parents=True, exist_ok=True)
        self.path = directory / (hashlib.sha256(key.encode()).hexdigest() + '.json')
        self.initial = copy.deepcopy(initial)
        self.closed = False

    def run(self, reducer, *, write=True):
        if self.closed:
            raise StoreUnavailable('API state oracle is closed')
        with self.path.with_suffix('.lock').open('a+b') as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            state = json.loads(self.path.read_text()) if self.path.exists() else copy.deepcopy(self.initial)
            result = reducer(state)
            if write:
                fd, name = tempfile.mkstemp(dir=self.path.parent, prefix='.pending-')
                try:
                    with os.fdopen(fd, 'w') as output:
                        json.dump(state, output)
                        output.flush()
                        os.fsync(output.fileno())
                    os.replace(name, self.path)
                    directory = os.open(self.path.parent, os.O_RDONLY)
                    try:
                        os.fsync(directory)
                    finally:
                        os.close(directory)
                finally:
                    if os.path.exists(name):
                        os.unlink(name)
            return copy.deepcopy(result)

    def close(self):
        self.closed = True


def install(monkeypatch):
    from gateway.platforms import api_server_response_store, api_server_run_idempotency

    def factory(home, key, initial, **kwargs):
        return FileDocument(home, key, initial)

    monkeypatch.setattr(api_server_response_store, 'open_coordination_document', factory)
    monkeypatch.setattr(api_server_run_idempotency, 'open_coordination_document', factory)
