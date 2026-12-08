"""SQL-free CP reducer proofs; constructor activation is a separate acceptance gate."""
from __future__ import annotations

import copy
import socket
import sqlite3
from pathlib import Path

import pytest

from hermes_cli.control_plane import ControlPlaneError
from persistence.aurora._transport import AuroraTransport
from persistence.aurora.coordination_cp.state_meta import CPStateMeta
from persistence.aurora.coordination_cp.transaction import CoordinationClient, GraphTransaction, Owner
from persistence.aurora.coordination_cp import transaction
from persistence.core.context import ProfileScope
from persistence.core.errors import AuthorityRefusal, PermanentStoreError, PersistenceError, StoreUnavailable
from tests.persistence.aurora import worker_graph_helpers as helpers

owned_graph = helpers.owned_graph


@pytest.fixture(autouse=True)
def isolated_cp(monkeypatch):
    for key in ('HERMES_CONTROL_PLANE_URL', 'HERMES_AURORA_CP_URL', 'AURORA_CP_URL', 'HERMES_CP_URL'):
        monkeypatch.setenv(key, 'http://127.0.0.1:4')
    original = socket.socket.connect

    def connect(sock, address):
        if sock.family in (socket.AF_INET, socket.AF_INET6):
            assert address[0] in ('127.0.0.1', '::1'), f'Nonloopback socket refused: {address}'
        return original(sock, address)

    monkeypatch.setattr(socket.socket, 'connect', connect)
    monkeypatch.setattr(sqlite3, 'connect', lambda *a, **kw: pytest.fail(f'SQLite forbidden, including memory: {a}'))


@pytest.fixture
def cp(owned_graph, monkeypatch):
    for key in ('HERMES_CONTROL_PLANE_URL', 'HERMES_AURORA_CP_URL', 'AURORA_CP_URL', 'HERMES_CP_URL'):
        monkeypatch.setenv(key, 'http://127.0.0.1:4')
    client = CoordinationClient(owned_graph.remote.transport, Owner('a' * 32, '/fixture'))
    owned_graph.transaction = GraphTransaction(client, read_only=False)
    owned_graph.meta = CPStateMeta(owned_graph.transaction)
    return owned_graph


def test_public_metadata_all_verbs_literal_text_order_and_raw_namespace(cp):
    cp.snapshot['authority']['receipts'] = [{'key': 'P_%\\A', 'value': 'RAW, not JSON'}]
    meta = cp.meta
    assert meta.get('absent') is None
    assert not meta.replace('absent', 'old', 'new')
    meta.set('P_%\\A', '"literal JSON TEXT"')
    meta.set('p_%\\z', '{malformed JSON 🌊')
    meta.set('pXother', 'not a prefix match')
    meta.set('P_%\\A', 'updated')
    assert meta.get('P_%\\A') == 'updated'
    assert meta.get('p_%\\A') is None
    assert [(r.key, r.value) for r in meta.list_prefix('p_%\\')] == [
        ('P_%\\A', 'updated'), ('p_%\\z', '{malformed JSON 🌊')]
    assert not meta.replace('P_%\\A', 'wrong', 'bad')
    assert meta.replace('P_%\\A', 'updated', 'new')
    assert meta.get('P_%\\A') == 'new'
    assert cp.snapshot['authority']['receipts'] == [{'key': 'P_%\\A', 'value': 'RAW, not JSON'}]
    assert cp.snapshot['revisions'] == dict.fromkeys(helpers.DOMAINS, 7)


def test_prefix_unicode_is_not_casefolded(cp):
    cp.meta.set('Ä', 'upper')
    cp.meta.set('ä', 'lower')
    assert [(r.key, r.value) for r in cp.meta.list_prefix('Ä')] == [('Ä', 'upper')]


@pytest.mark.parametrize('verb', [lambda m: m.get(''), lambda m: m.set('', 'v'),
                                  lambda m: m.replace('', 'x', 'y'), lambda m: m.list_prefix('')])
def test_empty_keys_refuse_before_http(cp, verb):
    with pytest.raises(ValueError):
        verb(cp.meta)
    assert cp.requests == []


@pytest.mark.parametrize('domain', helpers.DOMAINS)
def test_each_existing_clock_conflict_uses_fresh_state(cp, domain):
    observed = []

    def competing(state, body):
        if state.replaces == 1:
            state.snapshot['revisions'][domain] += 1
            state.snapshot['metadata']['entries'].append({'key': 'concurrent', 'value': 'fresh'})

    cp.before_replace = competing

    def reduce(state):
        observed.append(copy.deepcopy(state.metadata['entries']))
        state.authority['receipts'].append({'key': 'receipt', 'value': 'raw'})

    cp.transaction.run(reduce, write=True)
    assert observed == [[], [{'key': 'concurrent', 'value': 'fresh'}]]
    assert cp.snapshot['authority']['receipts'] == [{'key': 'receipt', 'value': 'raw'}]
    assert cp.snapshot['revisions'] == {d: 2 if d == domain else 1 for d in helpers.DOMAINS}
    assert cp.reads == cp.replaces == 2


@pytest.mark.parametrize('status,payload', [
    (0, b''), (503, {'detail': 'uncertain'}), (200, {}), (200, {'revisions': {}}),
    (200, {'revisions': dict.fromkeys(helpers.DOMAINS, 0)}),
    (200, {'revisions': dict.fromkeys(helpers.DOMAINS, True)}),
    (422, {'detail': {'reason': 'revision_conflict'}}),
    (409, {'detail': {'reason': 'storage_unavailable'}}),
])
def test_unknown_replace_outcome_never_retries_or_falls_back(cp, status, payload):
    cp.replace_reply = status, payload
    with pytest.raises(PersistenceError):
        cp.meta.set('x', 'v')
    assert cp.reads == cp.replaces == 1


@pytest.mark.parametrize('cause', [None, ControlPlaneError('wrong status', status=422), RuntimeError('spoof')])
def test_unproven_conflict_cannot_replay(cp, monkeypatch, cause):
    original = cp.transaction.client.call
    seen = []

    def call(path, **body):
        seen.append(path)
        if path.endswith('/replace'):
            raise AuthorityRefusal('revision_conflict') from cause
        return original(path, **body)

    monkeypatch.setattr(cp.transaction.client, 'call', call)
    with pytest.raises(AuthorityRefusal):
        cp.meta.set('x', 'y')
    assert seen == ['worker-graph/read', 'worker-graph/replace']


def test_shared_owner_contention_survives_more_than_four_rounds(cp):
    def competing(state, body):
        if state.replaces <= 7:
            state.snapshot['revisions']['authority'] += 1
            state.snapshot['metadata']['entries'] = [{'key': 'peer', 'value': str(state.replaces)}]

    cp.before_replace = competing
    cp.meta.set('mine', 'saved')
    assert cp.reads == cp.replaces == 8
    assert cp.meta.get('peer') == '7'
    assert cp.meta.get('mine') == 'saved'


def test_revision_conflict_attempt_bound(cp):
    cp.before_replace = lambda s, b: s.snapshot['revisions'].__setitem__('metadata', s.replaces)
    with pytest.raises(AuthorityRefusal, match='revision_conflict'):
        cp.meta.set('x', 'v')
    assert cp.reads == cp.replaces == 16


def test_conflict_backoff_is_jittered_capped_and_finite(monkeypatch):
    sleeps = []
    ranges = []

    def uniform(low, high):
        ranges.append((low, high))
        return low

    monkeypatch.setattr(transaction.random, 'uniform', uniform)
    monkeypatch.setattr(transaction.time, 'sleep', sleeps.append)
    conflict = AuthorityRefusal('revision_conflict')
    conflict.__cause__ = ControlPlaneError('rollback', status=409)
    assert all(transaction.retry_conflict(conflict, n) for n in range(15))
    assert not transaction.retry_conflict(conflict, 15)
    assert len(sleeps) == len(ranges) == 15
    assert ranges[:3] == [(0.0125, 0.025), (0.025, 0.05), (0.05, 0.1)]
    assert ranges[5:] == [(0.4, 0.8)] * 10
    assert sleeps == [low for low, high in ranges]


@pytest.mark.parametrize('reason,status', [
    ('storage_unavailable', 409), ('owner_mismatch', 409), ('stale_epoch', 409),
    ('revision_conflict', 422), ('revision_conflict', 503), ('revision_conflict', None),
])
def test_non_conflicts_neither_back_off_nor_retry(monkeypatch, reason, status):
    def forbidden(*args):
        pytest.fail('Unproven rollback cannot back off or replay')

    monkeypatch.setattr(transaction.time, 'sleep', forbidden)
    monkeypatch.setattr(transaction.random, 'uniform', forbidden)
    error = AuthorityRefusal(reason)
    if status is not None:
        error.__cause__ = ControlPlaneError('refusal', status=status)
    assert not transaction.retry_conflict(error, 0)


@pytest.mark.parametrize('cancel', [RuntimeError, KeyboardInterrupt, SystemExit])
def test_crossdomain_reducer_failure_publishes_nothing(cp, cancel):
    before = copy.deepcopy(cp.snapshot)

    def reduce(state):
        state.metadata['entries'].append({'key': 'metadata', 'value': 'legacy'})
        state.authority['receipts'].append({'key': 'authority', 'value': 'raw'})
        state.ledger['subagents'].append({'incomplete': 'never sent'})
        state.workers['receipts'].append({'incomplete': 'never sent'})
        raise cancel('after multiple domain effects')

    with pytest.raises(cancel):
        cp.transaction.run(reduce, write=True)
    assert cp.snapshot == before and cp.replaces == 0
    cp.meta.set('healthy', 'retry')
    assert cp.meta.get('healthy') == 'retry'


@pytest.mark.parametrize('mutation', [
    lambda s: s.metadata['entries'].append({'key': 'x', 'value': None}),
    lambda s: s.workers['receipts'].append({'execution_id': 'orphan', 'sequence': 1,
                                           'payload_digest': 'p', 'result_json': 'raw'}),
    lambda s: s.authority['epochs'].append({'singleton': 2, 'epoch': 1, 'instance_id': 'i'}),
])
def test_invalid_proposal_never_reaches_replace(cp, mutation):
    before = copy.deepcopy(cp.snapshot)
    with pytest.raises(PermanentStoreError):
        cp.transaction.run(mutation, write=True)
    assert cp.snapshot == before and cp.replaces == 0


@pytest.mark.parametrize('domain', helpers.DOMAINS)
def test_exhaustion_refuses_reducer_but_reads_still_work(cp, domain):
    cp.snapshot['revisions'][domain] = 2**63 - 1
    with pytest.raises(PermanentStoreError):
        cp.transaction.run(lambda s: pytest.fail('exhausted reducer reached'), write=True)
    assert cp.meta.get('absent') is None
    assert cp.replaces == 0


def test_read_only_and_closed_handles_do_not_write(cp):
    cp.transaction.read_only = True
    assert cp.meta.get('absent') is None
    with pytest.raises(PermanentStoreError, match='read-only'):
        cp.meta.set('k', 'v')
    assert cp.replaces == 0
    cp.transaction.close()
    before = list(cp.requests)
    with pytest.raises(StoreUnavailable, match='closed'):
        cp.meta.get('k')
    assert cp.requests == before


def test_unprovisioned_read_is_not_empty(cp):
    cp.read_reply = 409, {'detail': {'reason': 'storage_unavailable'}}
    with pytest.raises(AuthorityRefusal) as error:
        cp.meta.get('absent')
    assert error.value.reason == 'storage_unavailable'
    assert cp.replaces == 0


def test_missing_endpoint_is_not_empty(cp):
    cp.read_reply = 404, {'detail': 'old control plane'}
    with pytest.raises(StoreUnavailable):
        cp.meta.get('absent')
    assert cp.replaces == 0


def test_dead_cp_has_no_sqlite_fallback(tmp_path):
    before = list(tmp_path.iterdir())
    client = CoordinationClient(AuroraTransport(base_url='http://127.0.0.1:4', timeout=0.1),
                                Owner('a' * 32, str(tmp_path)))
    repository = CPStateMeta(GraphTransaction(client, read_only=False))
    with pytest.raises(StoreUnavailable):
        repository.get('k')
    with pytest.raises(StoreUnavailable):
        repository.set('k', 'v')
    assert list(tmp_path.iterdir()) == before


@pytest.mark.parametrize('identity', ['', 'A' * 32, 'a' * 31, 'a' * 33, ' ' + 'a' * 32, 'a' * 32 + '\n\n', '\ufeff' + 'a' * 32])
def test_owner_rejects_malformed_identity_without_normalizing_or_minting(tmp_path, identity):
    path = tmp_path / 'install_id'
    path.write_text(identity, encoding='utf-8')
    before = list(tmp_path.iterdir())
    scope = ProfileScope(tmp_path / 'profiles' / 'named', name='label-is-not-owner')
    with pytest.raises(StoreUnavailable):
        Owner.existing(tmp_path, scope)
    assert path.read_text(encoding='utf-8') == identity  # windows-footgun: ok -- prove malformed identity bytes were not normalized
    assert list(tmp_path.iterdir()) == before


def test_owner_uses_physical_identity_and_canonical_home_not_label(tmp_path):
    (tmp_path / 'install_id').write_text('a' * 32 + '\n', encoding='utf-8')
    real = tmp_path / 'real'
    real.mkdir()
    alias = tmp_path / 'alias'
    alias.symlink_to(real, target_is_directory=True)
    scope = ProfileScope(alias, name='never-sent-as-owner')
    assert Owner.existing(tmp_path, scope).wire() == {'install_id': 'a' * 32, 'profile_home': str(real)}


def test_missing_and_failed_owner_reads_are_write_free(tmp_path, monkeypatch):
    scope = ProfileScope(tmp_path, name='default')
    before = list(tmp_path.iterdir())
    with pytest.raises(StoreUnavailable):
        Owner.existing(tmp_path, scope)
    assert list(tmp_path.iterdir()) == before
    monkeypatch.setattr(Path, 'read_text', lambda *a, **kw: (_ for _ in ()).throw(PermissionError('unreadable')))
    with pytest.raises(StoreUnavailable):
        Owner.existing(tmp_path, scope)
    assert list(tmp_path.iterdir()) == before


def test_detached_read_result_does_not_mutate_retained_snapshot(cp):
    held = []

    def read(state):
        held.append(state)
        return state.authority['receipts']

    result = cp.transaction.run(read, write=False)
    result.append({'key': 'outside', 'value': 'not published'})
    assert held[0].authority['receipts'] == []
    assert cp.snapshot['authority']['receipts'] == []


def test_oversized_read_is_complete_but_mutation_refuses_without_truncating(cp):
    entries = [{'key': str(i), 'value': 'literal'} for i in range(10001)]
    cp.snapshot['metadata']['entries'] = entries
    assert cp.meta.get('10000') == 'literal'
    assert len(cp.meta.list_prefix('1')) == len([r for r in entries if r['key'].startswith('1')])
    before = copy.deepcopy(cp.snapshot)
    with pytest.raises(PermanentStoreError):
        cp.meta.set('0', 'not published')
    assert cp.snapshot == before and cp.replaces == 0


def test_lazy_result_refuses_before_publication(cp):
    with pytest.raises(PermanentStoreError, match='unsupported result'):
        cp.transaction.run(lambda s: iter(s.metadata['entries']), write=True)
    assert cp.replaces == 0


def test_close_during_reducer_prevents_publication(cp):
    def reduce(state):
        state.metadata['entries'].append({'key': 'k', 'value': 'v'})
        cp.transaction.close()

    with pytest.raises(StoreUnavailable, match='closed'):
        cp.transaction.run(reduce, write=True)
    assert cp.snapshot['metadata']['entries'] == [] and cp.replaces == 0
