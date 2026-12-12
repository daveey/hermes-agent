"""Retained graph size is not the mutation budget; no SQL fallback."""
import copy
from types import SimpleNamespace

import pytest

from hermes_cli.control_plane import ControlPlaneError
from persistence.aurora._worker_graph_rows import DOMAINS, TABLES
from persistence.aurora.coordination_cp.bindings import CPBindings
from persistence.aurora.coordination_cp.profile_graph import EXTRA_TABLES, PROFILE_DOMAINS, ProfileTransaction
from persistence.aurora.coordination_cp.subagents import CPSubagents
from persistence.aurora.coordination_cp.transaction import GraphTransaction
from persistence.core.errors import AuthorityRefusal, PermanentStoreError, StoreUnavailable


class Client:
    def __init__(self, profile=False):
        self.state = {name: {} for name in (PROFILE_DOMAINS if profile else DOMAINS)}
        for table in (*TABLES, *EXTRA_TABLES) if profile else TABLES:
            self.state[table.domain][table.label] = []
        self.state['authority']['epochs'] = [dict(singleton=1, epoch=7, instance_id='gateway')]
        self.revisions = dict.fromkeys(self.state, 0)
        self.calls = []
        self.unknown = False
        self.conflict = False

    def call(self, path, **body):
        self.calls.append((path, copy.deepcopy(body)))
        if path.endswith('/pages'):
            if self.conflict and len(self.calls)==2:
                self.conflict = False
                self.revisions['authority'] += 1
                error = AuthorityRefusal('revision_conflict')
                raise error from ControlPlaneError('conflict', status=409)
            assert body['expected_revisions'] in (None, self.revisions)
            query = body['tables'][0]
            domain, label = query['table'].split('.')
            start = query['after'] or 0
            rows = self.state[domain][label][start:start+query['limit']]
            after = start+len(rows)
            return dict(revisions=copy.deepcopy(self.revisions), pages={query['table']: dict(rows=copy.deepcopy(rows),
                next=after if after < len(self.state[domain][label]) else None)})
        assert path == 'worker-graph/patch'
        assert body['expected_revisions']==self.revisions
        if self.unknown:
            raise StoreUnavailable('ack lost')
        for change in body['changes']:
            domain, label = change['table'].split('.')
            table = next(t for t in (*TABLES, *EXTRA_TABLES) if (t.domain,t.label)==(domain,label))
            key = lambda row: tuple(row[k] for k in table.keys)
            deleted = {key(row) for row in change['deletes']}
            rows = [row for row in self.state[domain][label] if key(row) not in deleted]
            for row in change['puts']:
                index = next((i for i,r in enumerate(rows) if key(r)==key(row)), len(rows))
                if index==len(rows):
                    rows.append(row)
                else:
                    rows[index]=row
            for moved in change.get('moves', []):
                index = next(i for i,r in enumerate(rows) if key(r)==key(moved))
                rows.append(rows.pop(index))
            self.state[domain][label]=rows
        self.revisions = {k: v+1 for k,v in self.revisions.items()}
        return dict(revisions=self.revisions)


def populated(profile=False):
    client = Client(profile)
    client.state['authority']['receipts'] = [dict(key=f'unrelated-{i}', value='raw\x00🌊') for i in range(10001)]
    client.state['authority']['routing'] = [dict(scope='', session_key=f'route-{i}', entry_json='opaque', updated_at=0) for i in range(10001)]
    return client


def test_populated_binding_boot_and_subagent_shutdown_use_bounded_pages_and_delta():
    client = populated()
    transaction = GraphTransaction(client, read_only=False, preserve_epoch=True, paginated=True)
    before = copy.deepcopy(client.state)
    assert CPBindings(transaction).release_handed_off_receipts(epoch=7, lanes=frozenset({'api'})) == {}
    assert client.state == before
    assert client.calls[-1][1]['changes'] == []
    client = populated(profile=True)
    client.state['ledger']['subagents'] = [dict(subagent_id='s', state='running', pinned=0, stop_cause=None,
        owner_pid=42, owner_started_at=None, record_json='{}', created_at=0, updated_at=0, expires_at=None)]
    transaction = ProfileTransaction(client, read_only=False, paginated=True)
    assert CPSubagents(transaction).mark_subagents_gateway_shutdown(owner_pid=42)==1
    assert client.state['ledger']['subagents'][0]['stop_cause']=='gateway_shutdown'
    assert len(client.state['authority']['receipts'])==10001
    assert len(client.state['authority']['routing'])==10001
    assert len(client.calls[-1][1]['changes'])==1
    assert all(path in ('worker-graph/pages','worker-graph/patch') for path, _ in client.calls)


def test_cross_page_conflict_restarts_and_unknown_patch_never_replays():
    client = populated()
    transaction = GraphTransaction(client, read_only=False, paginated=True)
    client.conflict = True
    assert transaction.run(lambda s: len(s.authority['receipts']), write=False)==10001
    assert sum(body['expected_revisions'] is None for path,body in client.calls)==2
    client.calls.clear()
    client.unknown = True
    with pytest.raises(StoreUnavailable, match='ack lost'):
        transaction.run(lambda s: s.authority['receipts'].append(dict(key='new',value='v')), write=True)
    assert sum(path.endswith('/patch') for path,_ in client.calls)==1
    assert sum(body.get('expected_revisions') is None for path,body in client.calls)==1


def test_delta_rejects_reorder_oversized_mutation_and_invalid_retained_rows():
    client = populated()
    client.state['authority']['receipts'].append(dict(key='extra', value='v'))
    transaction = GraphTransaction(client, read_only=False, paginated=True)
    with pytest.raises(PermanentStoreError, match='budget'):
        transaction.run(lambda s: s.authority['receipts'].reverse(), write=True)
    with pytest.raises(PermanentStoreError, match='budget'):
        transaction.run(lambda s: s.authority['receipts'].clear(), write=True)
    client.state['authority']['receipts'][-1]['value'] = 7
    with pytest.raises(PermanentStoreError):
        transaction.run(lambda s: None, write=True)
    assert not any(path.endswith('/patch') for path,_ in client.calls)


def test_existing_reducers_preserve_reordered_survivors_and_rekey_positions(monkeypatch):
    from persistence.aurora.coordination_cp.hygiene import CPHygiene
    from persistence.aurora.coordination_cp.routing import CPRouting
    from persistence.aurora.coordination_cp.profile_identity import CPProfileIdentity
    monkeypatch.setattr('persistence.aurora.coordination_cp.hygiene.time.time', lambda: 100)
    monkeypatch.setattr('persistence.aurora.coordination_cp.hygiene.holder_process_is_dead', lambda h: False)
    client = Client(profile=True)
    client.state['workers']['compression_locks'] = [
        dict(session_id='expired', holder='old', acquired_at=1, expires_at=2),
        dict(session_id='live', holder='live', acquired_at=1, expires_at=200)]
    transaction = ProfileTransaction(client, read_only=False, paginated=True)
    assert CPHygiene(transaction).try_acquire_compression_lock(session_id='expired', holder='new')
    assert [r['session_id'] for r in client.state['workers']['compression_locks']] == ['live', 'expired']
    client.state['authority']['routing'] = [
        dict(scope='a', session_key='agent:old:chat', entry_json='{}', updated_at=0),
        dict(scope='b', session_key='unrelated', entry_json='{}', updated_at=0)]
    assert CPRouting(transaction).replace_routing_entries({'agent:old:chat': '{}'}, routing_scope='a') == set()
    assert [r['scope'] for r in client.state['authority']['routing']] == ['b', 'a']
    client.state['authority']['routing'].reverse()
    counts = CPProfileIdentity(transaction).rekey_profile('old', 'new')
    assert counts.gateway_routing == 1
    assert [r['session_key'] for r in client.state['authority']['routing']] == ['agent:new:chat', 'unrelated']


def test_order_plans_match_all_small_permutations():
    from itertools import permutations
    for order in permutations(['a', 'b', 'c', 'new']):
        client = Client()
        client.state['metadata']['entries'] = [dict(key=k, value='v') for k in ['a', 'b', 'c']]
        transaction = GraphTransaction(client, read_only=False, paginated=True)
        def reduce(state):
            state.metadata['entries'] = [dict(key=k, value='v') for k in order]
        transaction.run(reduce, write=True)
        assert [r['key'] for r in client.state['metadata']['entries']] == list(order)
