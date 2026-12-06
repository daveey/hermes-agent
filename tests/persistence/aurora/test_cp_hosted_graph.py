"""Hosted typed cuts via owned HTTP; SQLite veto includes :memory:."""
from __future__ import annotations

import copy
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace

import pytest

from hermes_cli.control_plane import ControlPlaneClient
from persistence.aurora._transport import AuroraTransport
from persistence.aurora.coordination_cp.hosted_graph import (
    HOSTED_DOMAINS, HostedGraphTransaction, HostedPlacementTransaction, HostedSnapshot, HostedTransferTransaction,
)
from persistence.aurora.coordination_cp.hosted_schema import CHECKS, TABLES, validate
from persistence.aurora.coordination_cp.profile_graph import EXTRA_TABLES, PROFILE_DOMAINS
from persistence.aurora.coordination_cp.transaction import CoordinationClient, Owner
from persistence.core.errors import PermanentStoreError, PersistenceError
from tests.persistence.aurora import test_cp_pure_transactions as pure
from tests.persistence.aurora import worker_graph_helpers as helpers

isolated_cp = pure.isolated_cp


def empty():
    return {table.label: [] for table in TABLES}


def profile():
    state = helpers.empty()
    for table in EXTRA_TABLES:
        state.setdefault(table.domain, {})[table.label] = []
    state['hosted'] = empty()
    state['revisions'] = dict.fromkeys(HOSTED_DOMAINS, 0)
    return state


def sample():
    value = empty()
    for table in TABLES:
        for index in (2, 1):
            row = {field: None if kind.endswith('?') and index == 2 else
                   f'{field}-{index}' if kind.startswith('s') else
                   index+0.25 if kind.startswith('f') else index for field, kind in table.columns.items()}
            for label, field, operator, bound in CHECKS:
                if label == table.label and operator == 'in':
                    row[field] = bound[0]
                elif label == table.label and operator == '=':
                    row[field] = bound
            value[table.label].append(row)
        if table.label == 'hosted_room_policy_capacity':
            value[table.label] = value[table.label][:1]
    return value


@pytest.fixture
def cp(isolated_cp, monkeypatch):
    for key in ('HERMES_CONTROL_PLANE_URL', 'HERMES_AURORA_CP_URL', 'AURORA_CP_URL', 'HERMES_CP_URL'):
        monkeypatch.setenv(key, 'http://127.0.0.1:4')
    state = SimpleNamespace(profile=profile(), shared=empty(), shared_revision=0, reads=0, replaces=0,
                            before_replace=None, read_reply=None, replace_reply=None, requests=[])
    state.profiles = {'/fixture': state.profile, '/fixture/profiles/b': profile()}

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            return None

        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
            if getattr(state, 'extension', None) is not None and state.extension(self, body):
                return
            assert body.pop('install_id') == 'a'*32
            home = body.pop('profile_home')
            target = state.profiles[home]
            state.requests.append((self.path, copy.deepcopy(body)))
            standalone = '/hosted/' in self.path
            transfer = '/hosted-transfer/' in self.path
            shared = body.pop('placement', None) == 'shared' if standalone else False
            if self.path.endswith('/read'):
                state.reads += 1
                assert not body
                response = {'revision': state.shared_revision if shared else target['revisions']['hosted'],
                            'snapshot': state.shared if shared else target['hosted']} if standalone else target
                if transfer:
                    response = {**response, 'shared': state.shared, 'shared_revision': state.shared_revision}
                reply = state.read_reply or (200, copy.deepcopy(response))
            else:
                state.replaces += 1
                if state.before_replace is not None:
                    state.before_replace(state, body)
                if standalone:
                    expected = body.pop('expected_revision')
                    old = state.shared_revision if shared else target['revisions']['hosted']
                    conflict = expected != old
                else:
                    conflict = body.pop('expected_revisions') != target['revisions']
                    if transfer:
                        conflict |= body.pop('expected_shared_revision') != state.shared_revision
                if conflict:
                    reply = (409, {'detail': {'reason': 'revision_conflict'}})
                elif standalone:
                    if shared:
                        state.shared = body['snapshot']
                        state.shared_revision += 1
                    else:
                        target['hosted'] = body['snapshot']
                        target['revisions']['hosted'] += 1
                    reply = (200, {'revision': old+1})
                else:
                    clocks = {key: old+1 for key, old in target['revisions'].items()}
                    target.clear()
                    target.update({'revisions': clocks, **body})
                    reply = (200, {'revisions': clocks, **({'shared_revision': state.shared_revision} if transfer else {})})
                reply = state.replace_reply or reply
            status, payload = reply
            if status == 0:
                self.close_connection = True
                self.connection.close()
                return
            encoded = json.dumps(payload).encode()
            self.send_response(status)
            self.send_header('Content-Type', 'application/json')
            self.send_header('Content-Length', str(len(encoded)))
            self.end_headers()
            self.wfile.write(encoded)

    server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
    thread = threading.Thread(target=server.serve_forever, kwargs={'poll_interval': 0.01})
    thread.start()
    transport = AuroraTransport(client=ControlPlaneClient(f'http://127.0.0.1:{server.server_port}', token='owned'))
    state.client = CoordinationClient(transport, Owner('a'*32, '/fixture'))
    state.other_client = CoordinationClient(transport, Owner('a'*32, '/fixture/profiles/b'))
    state.graph = HostedGraphTransaction(state.client, read_only=False)
    state.single = HostedPlacementTransaction(state.client, placement='profile', read_only=False)
    state.shared_tx = HostedPlacementTransaction(state.client, placement='shared', read_only=False)
    state.transfer = HostedTransferTransaction(state.client, read_only=False)
    try:
        yield state
    finally:
        transport.close()
        server.shutdown()
        server.server_close()
        thread.join(5)
        assert not thread.is_alive()


def test_graph_all_29_row_contracts_literal_nullable_order_no_sql(cp):
    rows = sample()
    rows['hosted_room_gateway_handoffs'] = []
    rows['hosted_room_legacy_imports'] = []
    literal = ' {"z":1,"z":2,"a":null} '
    rows['hosted_rooms'][0]['members_json'] = literal
    cp.profile['hosted'] = copy.deepcopy(rows)
    result = cp.graph.run(lambda state: state.hosted, write=True)
    assert result == rows
    assert cp.profile['revisions'] == dict.fromkeys(HOSTED_DOMAINS, 1)
    assert cp.profile['hosted']['hosted_rooms'][0]['members_json'] == literal
    result['hosted_rooms'].clear()
    assert cp.profile['hosted'] == rows


@pytest.mark.parametrize('kind', ['single', 'shared_tx', 'graph', 'transfer'])
def test_real_transport_valid_empty_read_and_write(cp, kind):
    tx = getattr(cp, kind)
    assert tx.run(lambda state: state.hosted, write=False) == empty()
    assert tx.run(lambda state: len(state.hosted), write=True) == 29
    assert cp.reads == 2 and cp.replaces == 1
    assert cp.shared_revision == (1 if kind == 'shared_tx' else 0)


@pytest.mark.parametrize('kind', ['single', 'shared_tx', 'graph', 'transfer'])
@pytest.mark.parametrize('status,reply', [(0, {}), (503, {'detail': 'uncertain'}),
                                        (409, {'detail': {'reason': 'storage_unavailable'}}), (200, {})])
def test_unknown_write_never_replayed_or_sqlite_fallback(cp, kind, status, reply):
    cp.replace_reply = status, reply
    with pytest.raises(PersistenceError):
        getattr(cp, kind).run(lambda state: state.hosted['hosted_room_retired_ids'].append(
            {'room_id': 'retired', 'retired_at': 1.0}), write=True)
    assert cp.reads == cp.replaces == 1


@pytest.mark.parametrize('domain', HOSTED_DOMAINS)
def test_conflict_each_original_clock_reduces_fresh_cut(cp, domain):
    def compete(state, body):
        if state.replaces == 1:
            state.profile['revisions'][domain] += 1
            state.profile['hosted']['hosted_room_retired_ids'].append({'room_id': 'concurrent', 'retired_at': 2.0})
    cp.before_replace = compete
    assert cp.graph.run(lambda state: len(state.hosted['hosted_room_retired_ids']), write=True) == 1
    assert cp.reads == cp.replaces == 2
    assert cp.profile['revisions'] == {key: 2 if key == domain else 1 for key in HOSTED_DOMAINS}


def test_transfer_conflict_fences_original_shared_clock_and_reobserves(cp):
    def compete(state, body):
        if state.replaces == 1:
            state.shared_revision += 1
            state.shared['hosted_room_retired_ids'].append({'room_id': 'shared', 'retired_at': 2.0})
    cp.before_replace = compete
    assert cp.transfer.run(lambda state: state.shared['hosted_room_retired_ids'], write=True) == [
        {'room_id': 'shared', 'retired_at': 2.0}]
    assert cp.reads == cp.replaces == 2
    assert cp.shared_revision == 1
    assert cp.requests[-1][1]['expected_shared_revision'] == 1
    assert 'shared' not in cp.requests[-1][1]


def test_transfer_source_mutation_refused_before_any_publication(cp):
    with pytest.raises(PermanentStoreError, match='immutable'):
        cp.transfer.run(lambda state: state.shared['hosted_room_retired_ids'].append(
            {'room_id': 'bad', 'retired_at': 1.0}), write=True)
    assert cp.replaces == 0 and cp.shared == empty()


@pytest.mark.parametrize('kind', ['single', 'shared_tx', 'graph', 'transfer'])
def test_reducer_failure_does_not_publish_any_effect(cp, kind):
    before = copy.deepcopy(cp.profile)
    def reducer(state):
        state.hosted['hosted_room_retired_ids'].append({'room_id': 'no', 'retired_at': 2.0})
        if hasattr(state, 'metadata'):
            state.metadata['entries'].append({'key': 'no', 'value': 'no'})
        raise ValueError('failed atomic transition')
    with pytest.raises(ValueError, match='failed atomic'):
        getattr(cp, kind).run(reducer, write=True)
    assert cp.profile == before and cp.shared == empty() and cp.replaces == 0


@pytest.mark.parametrize('kind', ['single', 'shared_tx', 'graph', 'transfer'])
@pytest.mark.parametrize('fence', ['read_only', 'closed'])
def test_lifecycle_fences_before_any_network(cp, kind, fence):
    tx = getattr(cp, kind)
    if fence == 'read_only':
        tx.read_only = True
    else:
        tx.close()
    with pytest.raises(PersistenceError):
        tx.run(lambda state: None, write=True)
    assert cp.requests == []


@pytest.mark.parametrize('kind', ['single', 'shared_tx', 'graph', 'transfer'])
def test_not_ready_propagates_never_empty_success(cp, kind):
    cp.read_reply = 409, {'detail': {'reason': 'storage_unavailable'}}
    with pytest.raises(PersistenceError):
        getattr(cp, kind).run(lambda state: state.hosted, write=False)
    assert cp.reads == 1 and cp.replaces == 0


@pytest.mark.parametrize('table', TABLES, ids=lambda table: table.label)
def test_all_table_caps_and_strict_fields_on_inbound_and_outbound(cp, table):
    value = empty()
    value[table.label] = [sample()[table.label][0]] * 10001
    with pytest.raises(PermanentStoreError):
        validate(value, bounded=True, placement='profile')
    value[table.label] = [{**sample()[table.label][0], 'sql': 'never allowed'}]
    with pytest.raises(PermanentStoreError):
        validate(value, bounded=False, placement='profile')


@pytest.mark.parametrize('label,field,operator,bound', CHECKS)
def test_source_checks_not_weakened_by_cp_schema(cp, label, field, operator, bound):
    value = sample()
    value['hosted_room_gateway_handoffs'] = []
    value['hosted_room_legacy_imports'] = []
    value[label][0][field] = ('forbidden' if isinstance(bound[0], str) else 999) if operator == 'in' else -999
    with pytest.raises(PermanentStoreError):
        validate(value, bounded=False, placement='profile')


def test_large_complete_read_supported_but_mutation_refuses_over_cap(cp):
    cp.profile['hosted']['hosted_room_retired_ids'] = [{'room_id': str(i), 'retired_at': 1.0} for i in range(10001)]
    assert cp.graph.run(lambda state: len(state.hosted['hosted_room_retired_ids']), write=False) == 10001
    with pytest.raises(PermanentStoreError):
        cp.graph.run(lambda state: None, write=True)
    assert cp.replaces == 0


@pytest.mark.parametrize('home', ['relative', '/a/../b', '/a//b', '/a/./b', '/a/', '//a'])
def test_canonical_owner_never_normalized_or_guessed(home):
    client = SimpleNamespace(owner=SimpleNamespace(profile_home=home))
    with pytest.raises(PermanentStoreError):
        HostedGraphTransaction(client, read_only=False)
