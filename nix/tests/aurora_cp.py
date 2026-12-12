"""Test-only loopback CP for packaged backend selection, not PostgreSQL proof.

Only empty-home startup is modeled. Unknown routes fail rather than returning
success, and owner/epoch state is shared across the real gateway's HTTP calls.
This file is not imported or included in the shipped Python runtime.
"""
from contextlib import contextmanager
import copy
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import threading
from urllib.parse import parse_qs, quote, urlsplit
from socket import gethostname

GRAPH_TABLES = dict(metadata=('entries',),
    authority=('receipts', 'targets', 'routing', 'peers', 'epochs'),
    ledger=('delegations', 'subagents'),
    workers=('executions', 'receipts', 'turn_leases', 'compression_locks', 'handoffs'),
    topics=('modes', 'bindings'), hygiene=('entries',), gateway=('obligations', 'heartbeats'))
HOSTED_TABLES = ('member_sessions', 'legacy_imports', 'rooms', 'events', 'retired_ids',
    'links', 'remote_runs', 'revoked_grants', 'peer_reservations', 'owed_revokes', 'driver_tasks',
    'attachment_blobs', 'attachments', 'driver_leases', 'policy_capacity', 'policy_cursors',
    'policy_threads', 'policy_events', 'policy_watermarks', 'policy_publications',
    'policy_transcript', 'policy_transcript_state', 'replicas', 'replica_events', 'router_claims',
    'gateway_handoffs', 'work_records_source', 'work_records_pending', 'work_records_invalid')


def empty_graph():
    graph = {domain: {table: [] for table in tables} for domain, tables in GRAPH_TABLES.items()}
    graph['hosted'] = {('hosted_rooms' if name == 'rooms' else 'hosted_room_' + name): []
                       for name in HOSTED_TABLES}
    return graph


def apply_graph_changes(graph, changes):
    for change in changes:
        domain, table = change['table'].split('.')
        rows = graph[domain][table]
        keys = {
            'metadata.entries': ('key',), 'authority.receipts': ('key',),
            'authority.targets': ('session_id',), 'authority.routing': ('scope', 'session_key'),
            'authority.peers': ('session_id',), 'authority.epochs': ('singleton',),
            'workers.executions': ('execution_id',),
            'workers.receipts': ('execution_id', 'sequence'),
            'workers.turn_leases': ('conversation_id',),
            'workers.compression_locks': ('session_id',),
            'workers.handoffs': ('session_id',),
            'ledger.delegations': ('delegation_id',), 'ledger.subagents': ('subagent_id',),
        }[change['table']]
        def identity(row):
            return tuple(row[key] for key in keys)
        deleted = {identity(row) for row in change['deletes']}
        rows[:] = [row for row in rows if identity(row) not in deleted]
        for row in change['puts']:
            index = next((i for i, old in enumerate(rows) if identity(old) == identity(row)), len(rows))
            rows[index:index + 1] = [copy.deepcopy(row)]
        for moved in change.get('moves', []):
            row = next(row for row in rows if identity(row) == identity(moved))
            rows.remove(row)
            rows.append(row)


class StartupState:
    def __init__(self):
        self.owners = {}
        self.calls = []
        self.unhandled = []
        self.lock = threading.Lock()
        self.env = {}

    def dispatch(self, method, path, body):
        self.calls.append((method, path, body))
        if method == 'POST' and path == '/v1/coordination/bootstrap/ensure':
            key = (body['install_id'], body['profile_home'])
            self.owners.setdefault(key, dict(epoch=None, revision=0, instance_id=None,
                graph=empty_graph(), clocks={name: 0 for name in (*GRAPH_TABLES, 'hosted')}))
            return 200, {**body, 'ready': True}
        if path.startswith(('/v1/runtime/', '/v1/state/')) or path == '/v1/sessions':
            return self.typed_routes(method, path, body)
        identity = body.get('physical_owner', body)
        owner = (identity.get('install_id'), identity.get('profile_home'))
        state = self.owners.get(owner)
        if state is None:
            return 409, {'detail': {'reason': 'ownership_conflict'}}
        if method == 'POST' and path == '/v1/coordination/direct-cutover/readiness':
            return 200, dict(identity, ready=True, epoch=state['epoch'], instance_id=state['instance_id'])
        graph_reply = self.graph_routes(method, path, body, state)
        if graph_reply is not None:
            return graph_reply
        return self.runtime_routes(method, path, body, state)

    def typed_routes(self, method, path, body):
        if method == 'GET' and path == '/v1/sessions':
            return 200, {'sessions': [], 'total': 0}
        owner = (body.get('install_id'), body.get('profile_home'))
        state = self.owners.get(owner)
        if state is None:
            return 409, {'detail': {'reason': 'ownership_conflict'}}
        if method == 'POST' and path == '/v1/runtime/epochs':
            state.update(epoch=(state['epoch'] or 0) + 1, instance_id=body['instance_id'])
            return 200, {'epoch': state['epoch']}
        if method == 'GET' and path == '/v1/runtime/epochs/latest':
            return 200, {'epoch': state['epoch']}
        if method == 'POST' and path == '/v1/runtime/recover':
            assert body['epoch'] == state['epoch']
            return 200, {'recovered': 0, 'recovered_workers': 0}
        if method == 'GET' and path == '/v1/runtime/admissions':
            return 200, {'admissions': [], 'has_more': False, 'next_after_seq': None}
        if method == 'GET' and path == '/v1/sessions':
            return 200, {'sessions': [], 'total': 0}
        if method == 'GET' and path in ('/v1/state/bindings', '/v1/state/subagents',
                                        '/v1/state/session-configs', '/v1/state/session-receipts'):
            return 200, {'items': [], 'next_cursor': None}
        self.unhandled.append((method, path, body))
        return 404, {'detail': 'Unsupported typed startup route: ' + path}

    def graph_routes(self, method, path, body, state):
        if method == 'POST' and path == '/v1/coordination/worker-graph/read':
            domains = tuple(GRAPH_TABLES)[:4]
            return 200, dict(revisions={name: state['clocks'][name] for name in domains},
                             **{name: copy.deepcopy(state['graph'][name]) for name in domains})
        if method == 'POST' and path == '/v1/coordination/worker-graph/replace':
            domains = tuple(GRAPH_TABLES)[:4]
            if body['expected_revisions'] != {name: state['clocks'][name] for name in domains}:
                return 409, {'detail': {'reason': 'revision_conflict'}}
            for name in domains:
                state['graph'][name] = copy.deepcopy(body[name])
                state['clocks'][name] += 1
            state['revision'] = state['clocks']['authority']
            return 200, dict(revisions={name: state['clocks'][name] for name in domains})
        if method == 'POST' and path == '/v1/coordination/worker-graph/pages':
            return 404, {'detail': 'legacy startup fixture has no batch route'}
        if method == 'POST' and path == '/v1/coordination/worker-graph/page':
            domain, table = body['table'].split('.')
            domains = tuple(GRAPH_TABLES) if body['graph'] == 'profile' else tuple(GRAPH_TABLES)[:4]
            clocks = {name: state['clocks'][name] for name in domains}
            return 200, dict(revisions=clocks, rows=copy.deepcopy(state['graph'][domain][table]), next=None)
        if method == 'POST' and path == '/v1/coordination/hosted-graph/read':
            return 200, dict(revisions=dict(state['clocks']), **copy.deepcopy(state['graph']))
        if method == 'POST' and path in ('/v1/coordination/hosted/replace',
                                         '/v1/coordination/hosted-attachments/replace'):
            assert not body.get('new_blobs'), 'Fixture does not publish attachment bytes'
            if body['expected_revision'] != state['clocks']['hosted']:
                return 409, {'detail': {'reason': 'revision_conflict'}}
            state['graph']['hosted'] = copy.deepcopy(body['snapshot'])
            state['clocks']['hosted'] += 1
            return 200, dict(revision=state['clocks']['hosted'])
        if method == 'POST' and path == '/v1/coordination/hosted/read':
            return 200, dict(revision=state['clocks']['hosted'], snapshot=copy.deepcopy(state['graph']['hosted']))
        if method == 'POST' and path == '/v1/coordination/runtime/sessions/listing/v2/metadata/page':
            return 200, dict(version=2, sessions=[], next_cursor=None)
        if method == 'POST' and path == '/v1/coordination/hosted-graph/replace':
            if body['expected_revisions'] != state['clocks']:
                return 409, {'detail': {'reason': 'revision_conflict'}}
            state['graph'] = {name: copy.deepcopy(body[name]) for name in state['clocks']}
            state['clocks'] = {name: value + 1 for name, value in state['clocks'].items()}
            state['revision'] = state['clocks']['authority']
            return 200, dict(revisions=dict(state['clocks']))
        if method == 'POST' and path == '/v1/coordination/worker-graph/patch':
            domains = body['expected_revisions']
            if any(state['clocks'][name] != value for name, value in domains.items()):
                return 409, {'detail': {'reason': 'revision_conflict'}}
            graph = copy.deepcopy(state['graph'])
            assert all(change['table'].split('.')[0] in domains for change in body['changes'])
            apply_graph_changes(graph, body['changes'])
            state['graph'] = graph
            for name in domains:
                state['clocks'][name] += 1
            state['revision'] = state['clocks']['authority']
            return 200, dict(revisions={name: state['clocks'][name] for name in domains})
        if method == 'POST' and path == '/v1/coordination/gateway-state/read':
            return 200, dict(revision=state['clocks']['gateway'], **copy.deepcopy(state['graph']['gateway']))
        if method == 'POST' and path == '/v1/coordination/gateway-state/replace':
            assert body['expected_revision'] == state['clocks']['gateway']
            state['graph']['gateway'] = {name: body[name] for name in GRAPH_TABLES['gateway']}
            state['clocks']['gateway'] += 1
            return 200, dict(revision=state['clocks']['gateway'])
        return None

    def runtime_routes(self, method, path, body, state):
        if method == 'GET' and path == '/v1/coordination/state-meta/prefix':
            entries = state['graph']['metadata']['entries']
            return 200, {'entries': [copy.deepcopy(row) for row in entries
                                     if row['key'].startswith(body['prefix'])]}
        if method == 'POST' and path == '/v1/coordination/runtime/sessions/generation-row':
            domains = tuple(GRAPH_TABLES)[:4]
            if body['expected_revisions'] != {name: state['clocks'][name] for name in domains}:
                return 409, {'detail': {'reason': 'revision_conflict'}}
            # This startup fixture has no session-writing route; absent is literal.
            return 200, dict(session=None)
        if method == 'POST' and path == '/v1/coordination/subagents/gateway-shutdown':
            # Empty-home lifecycle fixtures have no subagents to mark.
            assert state['graph']['ledger']['subagents'] == []
            assert type(body['owner_pid']) is int and body['owner_pid'] > 0
            assert body['preserve_epoch'] is True
            state['clocks']['ledger'] += 1
            return 200, dict(revision=state['clocks']['ledger'], updated=0)
        if method == 'POST' and path == '/v1/runtime/recover':
            if body['epoch'] != state['epoch']:
                return 409, {'detail': {'reason': 'stale_epoch'}}
            return 200, dict(recovered=0, recovered_workers=0)
        if method == 'POST' and path == '/v1/coordination/runtime/admissions/read':
            return 200, dict(admissions=[], has_more=False, next_after_seq=None)
        if method == 'POST' and path == '/v1/coordination/runtime/boot/read':
            return 200, dict(receipts=[], sessions=[], pending_admissions=[])
        if method == 'POST' and path == '/v1/coordination/worker-graph/session-observation/forget-finished':
            assert body['epoch'] == state['epoch']
            for name in tuple(GRAPH_TABLES)[:4]:
                state['clocks'][name] += 1
            state['revision'] = state['clocks']['authority']
            return 200, dict(deleted=0, scanned=0, next_cursor=None,
                             revisions={name: state['clocks'][name] for name in tuple(GRAPH_TABLES)[:4]})
        if method == 'POST' and path == '/v1/coordination/delegations/read':
            return 200, dict(revision=state['clocks']['ledger'], **copy.deepcopy(state['graph']['ledger']))
        if method == 'POST' and path == '/v1/coordination/delegations/replace':
            assert body['delegations'] == [] and body['subagents'] == []
            assert body['expected_revision'] == state['clocks']['ledger']
            state['clocks']['ledger'] += 1
            return 200, dict(revision=state['clocks']['ledger'])
        if method == 'POST' and path == '/v1/coordination/bindings/release-handed-off':
            assert body['epoch'] == state['epoch']
            state['revision'] += 1
            state['clocks']['authority'] = state['revision']
            return 200, dict(revision=state['revision'], handed_off={})
        if method == 'POST' and path == '/v1/coordination/runtime/sessions/original-cells/records/hydrated/title-catalog/read':
            return 200, dict(sessions=[], messages=[], receipts=[], routing=[], prompts=[],
                             prompt_revision=0, excluded_typed_legacy=[])
        if method == 'POST' and path in (
            '/v1/coordination/runtime/latest',
            '/v1/coordination/runtime/latest/conditional/read',
        ):
            value = {key: state[key] for key in ('epoch', 'revision', 'instance_id')}
            if path.endswith('/conditional/read'):
                return 200, dict(not_modified=False, token=str(state['revision']), value=value)
            return 200, value
        if method == 'POST' and path == '/v1/coordination/runtime/epochs':
            if body['expected_revision'] != state['revision']:
                return 409, {'detail': {'reason': 'revision_conflict'}}
            state.update(epoch=(state['epoch'] or 0) + 1,
                         revision=state['revision'] + 1, instance_id=body['instance_id'])
            state['clocks']['authority'] = state['revision']
            state['graph']['authority']['epochs'] = [dict(singleton=1, epoch=state['epoch'], instance_id=body['instance_id'])]
            return 200, {key: state[key] for key in ('epoch', 'revision', 'instance_id')}
        self.unhandled.append((method, path, body))
        return 404, {'detail': 'Unsupported packaged-startup fixture route: ' + path}


@contextmanager
def startup_cp(home: Path):
    state = StartupState()

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format, *args):
            pass

        def do_GET(self):
            if self.headers.get('Authorization') != 'Bearer packaged-startup-test':
                self.send_error(401)
                return
            target = urlsplit(self.path)
            if target.path.startswith(('/v1/coordination/state-meta', '/v1/runtime/', '/v1/state/')) or target.path.startswith(('/v1/sessions', '/v1/admissions/')):
                body = {key: values[0] for key, values in parse_qs(target.query).items()}
                with state.lock:
                    status, result = state.dispatch('GET', target.path, body)
                data = json.dumps(result).encode()
                self.send_response(status)
                self.send_header('Content-Type', 'application/json')
                self.send_header('Content-Length', str(len(data)))
                self.end_headers()
                self.wfile.write(data)
                return
            if (target.path != f'/v1/hosts/{quote(gethostname(), safe="")}/home-cutover-policy'
                    or parse_qs(target.query) != {'profile_home': [str(home.resolve())]}):
                self.send_error(404)
                return
            # This isolated fixture qualifies the retained physical-reader path;
            # it does not authorize enabling that path on any deployed home.
            data = json.dumps(dict(host=gethostname(), profile_home=str(home.resolve()),
                                   configured=True, physical_owner=True, revision=1)).encode()
            self.send_response(200)
            self.send_header('Content-Type', 'application/json')
            self.send_header('Content-Length', str(len(data)))
            self.send_header('Cache-Control', 'no-store')
            self.end_headers()
            self.wfile.write(data)

        def do_POST(self):
            if self.headers.get('Authorization') != 'Bearer packaged-startup-test':
                self.send_error(401)
                return
            body = json.loads(self.rfile.read(int(self.headers.get('Content-Length', '0'))))
            with state.lock:
                status, result = state.dispatch(self.command, urlsplit(self.path).path, body)
            data = json.dumps(result).encode()
            self.send_response(status)
            self.send_header('Content-Type', 'application/json')
            self.send_header('Content-Length', str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        do_PUT = do_POST
        do_PATCH = do_POST

        def do_DELETE(self):
            if self.headers.get('Authorization') != 'Bearer packaged-startup-test':
                self.send_error(401)
                return
            target = urlsplit(self.path)
            body = {key: values[0] for key, values in parse_qs(target.query).items()}
            with state.lock:
                status, result = state.dispatch('DELETE', target.path, body)
            data = json.dumps(result).encode()
            self.send_response(status)
            self.send_header('Content-Type', 'application/json')
            self.send_header('Content-Length', str(len(data)))
            self.end_headers()
            self.wfile.write(data)

    server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
    state.env = dict(HERMES_CONTROL_PLANE_URL=f'http://127.0.0.1:{server.server_port}',
                     HERMES_CONTROL_PLANE_TOKEN='packaged-startup-test', HERMES_AURORA_PRIMARY='1')
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    home.mkdir(parents=True, exist_ok=True)
    (home / 'aurora-cp.env').write_text(
        f'HERMES_CONTROL_PLANE_URL=http://127.0.0.1:{server.server_port}\n'
        'HERMES_CONTROL_PLANE_TOKEN=packaged-startup-test\n'
    )
    try:
        yield state
    finally:
        server.shutdown()
        server.server_close()
        thread.join()
