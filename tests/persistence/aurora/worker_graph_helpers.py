"""Test-owned adapters. Never exported into persistence or selected by config."""
from __future__ import annotations

import copy
import json
import threading
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace

import pytest

from hermes_cli.control_plane import ControlPlaneClient
from tests.persistence.aurora.legacy._local import LocalCoordination
from persistence.aurora._transport import AuroraTransport
from tests.persistence.aurora.legacy import _worker_graph as graph
from persistence.aurora._worker_graph_rows import DOMAINS, TABLES


def empty():
    state = {'revisions': dict.fromkeys(DOMAINS, 0), **{d: {} for d in DOMAINS}}
    for table in TABLES:
        state[table.domain][table.label] = []
    return state


def execution(eid='root', sid='sid', **changes):
    return dict(execution_id=eid, session_id=sid, kind='kanban', owner_epoch=1,
                generation=2, status='registered', adoption_digest='opaque digest', last_sequence=0) | changes


class Evaluator:
    """Explicit fixture bridge for the REAL existing SQL closures, not activation.

    setup is internal to graph; no caller setup is executed or missing domains
    auto-created. The method shape only makes selected existing closures testable.
    """
    check_epoch = LocalCoordination.check_epoch

    def __init__(self, remote):
        self.remote = remote
        self.path = Path('/test-owned-never-opened/aurora-coordination.db')

    def ensure_open(self):
        return None

    def store_adapter(self):
        # Constructor-only slot; selected graph closures never use file-backed
        # store/holder APIs. Deliberately provides no such methods.
        return object()

    def write(self, fn, *, setup=None, **kwargs):
        del setup, kwargs
        return graph.transition(self.remote, fn, write=True)

    def read(self, fn, **kwargs):
        del kwargs
        return graph.transition(self.remote, fn, write=False)

    @contextmanager
    def transaction(self, *, write=False):
        raise AssertionError('This fixture is not a general LocalCoordination replacement')
        yield


class Remote:
    def __init__(self, url):
        self.transport = AuroraTransport(client=ControlPlaneClient(url, token='owned-fixture'))

    def call(self, method, path, **body):
        return self.transport.request(method, '/v1/coordination/' + path,
                                      body={'install_id': 'a'*32, 'profile_home': '/fixture', **body})


def _finished_close_reply(state, body):
    from persistence.aurora.coordination_cp.session_observation import ObservedGraph, forget_finished
    from persistence.core.errors import PersistenceError

    state.reads += 1
    if state.read_reply is not None:
        return state.read_reply
    state.replaces += 1
    if state.before_replace is not None:
        state.before_replace(state, body)
    try:
        cut = ObservedGraph.decode({k: v for k, v in state.snapshot.items() if k != 'revisions'})
        deleted = forget_finished(cut, body['epoch'])
        state.snapshot.update(cut.wire())
        revisions = {d: old+1 for d, old in state.snapshot['revisions'].items()}
        state.snapshot['revisions'] = revisions
        response = (200, dict(deleted=deleted, scanned=1, next_cursor=None, revisions=revisions))
    except PersistenceError:
        response = (409, {'detail': {'reason': 'stale_epoch'}})
    return response if state.replace_reply is None else state.replace_reply


@pytest.fixture
def owned_graph(monkeypatch):
    for key in ('HERMES_CONTROL_PLANE_URL', 'HERMES_AURORA_CP_URL', 'AURORA_CP_URL', 'HERMES_CP_URL'):
        monkeypatch.setenv(key, 'http://127.0.0.1:4')
    state = SimpleNamespace(snapshot=empty(), reads=0, replaces=0, lock=threading.RLock(),
                            before_replace=None, read_reply=None, replace_reply=None, requests=[], snapshots={}, snapshot_calls=[])

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            return None

        def _snapshot(self, *, write):
            from persistence.aurora.coordination_cp.snapshots import PATH, canonical, digest

            assert self.path.startswith(PATH)
            key = self.path[len(PATH):]
            state.snapshot_calls.append((self.command, key))
            if write:
                body = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
                assert body.keys() == {'payload'} and digest(body['payload']) == key
                state.snapshots.setdefault(key, copy.deepcopy(body['payload']))
            if key not in state.snapshots:
                status, payload = 404, {'detail': {'reason': 'config_snapshot_not_found'}}
            else:
                payload = dict(config_hash=key, payload=state.snapshots[key],
                    byte_size=len(canonical(state.snapshots[key])), created_at='2026-01-01T00:00:00Z')
                status = 200
            encoded = json.dumps(payload).encode()
            self.send_response(status)
            self.send_header('Content-Type', 'application/json')
            self.send_header('Content-Length', str(len(encoded)))
            self.end_headers()
            self.wfile.write(encoded)

        def do_PUT(self):
            self._snapshot(write=True)

        def do_GET(self):
            self._snapshot(write=False)

        def _page(self, body):
            if body['expected_revisions'] is None:
                state.reads += 1
            if body['expected_revisions'] not in (None, state.snapshot['revisions']):
                response = (409, {'detail': {'reason': 'revision_conflict'}})
            else:
                domain, label = body['table'].split('.')
                start = body['after'] or 0
                rows = state.snapshot[domain][label][start:start+body['limit']]
                end = start + len(rows)
                response = (200, dict(revisions=state.snapshot['revisions'], rows=rows,
                    next=end if end < len(state.snapshot[domain][label]) else None))
            return response if state.read_reply is None else state.read_reply

        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
            assert body.pop('install_id') == 'a'*32 and body.pop('profile_home') == '/fixture'
            with state.lock:
                state.requests.append((self.path, copy.deepcopy(body)))
                if '/pick-observation/' in self.path:
                    assert body.pop('session_id') == state.snapshot['observation']['session_id']
                if self.path.endswith('/session-observation/forget-finished'):
                    response = _finished_close_reply(state, body)
                elif self.path == '/v1/coordination/runtime/bindings/receipt/read':
                    sid = body.pop('session_id')
                    assert not body
                    state.reads += 1
                    value = next((row['value'] for row in state.snapshot['authority']['receipts']
                                  if row['key'] == 'gateway.local_policy.v1:'+sid), None)
                    response = (200, {'value': value}) if state.read_reply is None else state.read_reply
                elif self.path.endswith('/pages'):
                    query = body['tables'][0]
                    status, page = self._page({**query, 'expected_revisions': body['expected_revisions']})
                    response = (status, dict(revisions=page['revisions'], pages={query['table']:
                        {key: page[key] for key in ('rows', 'next')}})) if status == 200 else (status, page)
                elif self.path.endswith('/session-facts'):
                    response = (200, dict(revisions=state.snapshot['revisions'], observation=state.snapshot['observation']))
                elif self.path.endswith('/read'):
                    assert not body
                    state.reads += 1
                    response = (200, copy.deepcopy(state.snapshot)) if state.read_reply is None else state.read_reply
                else:
                    if self.path.endswith('/patch'):
                        proposed = copy.deepcopy(state.snapshot)
                        proposed.pop('revisions')
                        for change in body.pop('changes'):
                            domain, label = change['table'].split('.')
                            table = next(t for t in TABLES if (t.domain, t.label) == (domain, label))
                            key = lambda row: tuple(row[k] for k in table.keys)
                            deleted = {key(row) for row in change['deletes']}
                            rows = [row for row in proposed[domain][label] if key(row) not in deleted]
                            for row in change['puts']:
                                index = next((i for i, old in enumerate(rows) if key(old) == key(row)), len(rows))
                                if index == len(rows):
                                    rows.append(row)
                                else:
                                    rows[index] = row
                            for moved in change.get('moves', []):
                                index = next(i for i,r in enumerate(rows) if key(r)==key(moved))
                                rows.append(rows.pop(index))
                            proposed[domain][label] = rows
                        body.pop('graph')
                        body = {**body, **proposed}
                    else:
                        assert self.path.endswith(('/replace', '/commit'))
                    state.replaces += 1
                    if state.before_replace is not None:
                        state.before_replace(state, body)
                    expected = body.pop('expected_revisions')
                    changed_target = (self.path.endswith('/commit') and body['observation'] != state.snapshot['observation'])
                    if expected != state.snapshot['revisions'] or changed_target:
                        response = (409, {'detail': {'reason': 'revision_conflict'}})
                    else:
                        revisions = {d: old+1 for d, old in state.snapshot['revisions'].items()}
                        state.snapshot = {'revisions': revisions, **copy.deepcopy(body)}
                        response = (200, {'revisions': revisions})
                        if self.path.endswith('/commit'):
                            state.snapshot['observation']['revision'] += 1
                            response[1]['session_revision'] = state.snapshot['observation']['revision']
                    if state.replace_reply is not None:
                        response = state.replace_reply
            status, payload = response
            if status == 0:
                # Simulate a committed replace whose response is lost, owned
                # connection only. The evaluator must not submit it again.
                self.close_connection = True
                self.connection.close()
                return
            encoded = payload if isinstance(payload, bytes) else json.dumps(payload).encode()
            self.send_response(status)
            self.send_header('Content-Type', 'application/json')
            self.send_header('Content-Length', str(len(encoded)))
            self.end_headers()
            self.wfile.write(encoded)

    server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
    thread = threading.Thread(target=server.serve_forever, kwargs={'poll_interval': 0.01})
    thread.start()
    remote = Remote(f'http://127.0.0.1:{server.server_port}')
    state.remote = remote
    state.local = Evaluator(remote)
    try:
        yield state
    finally:
        remote.transport.close()
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)
        assert not thread.is_alive()