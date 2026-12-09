"""Independent original-domain custody without unrelated authority snapshots."""
import copy
from types import SimpleNamespace

import pytest

from hermes_cli.control_plane import ControlPlaneError
from persistence.authority.coordination import OwnerStamp
from persistence.authority.subagents import SubagentState, SubagentWrite
from persistence.aurora.coordination_cp.coordination import CPCoordination
from persistence.aurora.coordination_cp.domain_transaction import DomainTransaction
from persistence.aurora.coordination_cp.profile_graph import ProfileTransaction
from persistence.core.errors import AuthorityRefusal, PermanentStoreError, StoreUnavailable
from tests.persistence.aurora.test_cp_delegations import delegation


class Client:
    def __init__(self):
        self.state = {'delegations': {'delegations': [], 'subagents': []},
                      'gateway-state': {'obligations': [], 'heartbeats': []}}
        self.clocks = dict.fromkeys(self.state, 0)
        self.calls = []
        self.conflicts = 0
        self.unknown = False

    def call(self, path, **body):
        self.calls.append((path, copy.deepcopy(body)))
        domain, action = path.split('/')
        # Any accidental worker/profile graph request fails before copying the
        # unrelated, potentially gigabyte-sized authority scope.
        assert domain in self.state
        if action == 'read':
            return {'revision': self.clocks[domain], **copy.deepcopy(self.state[domain])}
        assert action == 'replace'
        if self.conflicts:
            self.conflicts -= 1
            self.clocks[domain] += 1
            raise AuthorityRefusal('revision_conflict') from ControlPlaneError('conflict', status=409)
        assert body.pop('expected_revision') == self.clocks[domain]
        self.state[domain] = body
        self.clocks[domain] += 1
        if self.unknown:
            raise StoreUnavailable('commit acknowledged by server but reply lost')
        return {'revision': self.clocks[domain]}


@pytest.fixture
def narrow():
    client = Client()
    parent = ProfileTransaction(client, read_only=False, preserve_epoch=True)
    ledger = DomainTransaction(parent, 'ledger')
    gateway = DomainTransaction(parent, 'gateway')
    repo = CPCoordination(parent, ledger=ledger, gateway=gateway)
    return SimpleNamespace(client=client, parent=parent, ledger=ledger, gateway=gateway, repo=repo)


def test_subagents_delegations_and_obligations_use_complete_original_domains(narrow):
    n = narrow
    assert n.repo.list_inflight_subagents() == ()
    assert n.repo.put_subagent(subagent_id='child', expected=None, now=1,
        write=SubagentWrite(state=SubagentState.RESUMABLE, pinned=True, owner_pid=None,
            owner_started_at=None, stop_cause=None, document={'auto_promised': True}, expires_at=None))
    n.repo.record_delegation_dispatch(delegation_id='d', origin_session='origin',
        origin_ui_session_id='ui', parent_session_id='parent', dispatched_at=1,
        owner=OwnerStamp(pid=42, started_at=43), task={'goal': 'g'})
    assert n.repo.has_owed_subagents()
    assert len(n.repo.list_inflight_delegations()) == 1
    # Both ledgers survive each other's writes under one original ledger clock.
    assert len(n.client.state['delegations']['subagents']) == 1
    heartbeat = dict(backend_id='b', pid=3, started_at=1., last_heartbeat=2., profile='default', host='h')
    n.client.state['gateway-state']['heartbeats'].append(heartbeat)
    n.repo.record_delivery_obligation(obligation_id='o', session_key='s', platform='p', chat_id='c',
        thread_id=None, content='reply', owner=OwnerStamp(pid=42, started_at=43))
    n.repo.mark_obligation_delivered(obligation_id='o')
    assert n.client.state['gateway-state']['heartbeats'] == [heartbeat]
    assert n.client.state['gateway-state']['obligations'][0]['state'] == 'delivered'
    assert n.client.clocks == {'delegations': 2, 'gateway-state': 2}


def test_additive_recovery_provenance_and_legacy_omission_survive(narrow):
    first, second = delegation('d'), delegation('legacy')
    first['recovered_admission_id'] = 'exact-admission'
    narrow.client.state['delegations']['delegations'] = [first, second]
    narrow.repo.record_delegation_completion(delegation_id='d', state='completed', completed_at=5,
        event={'e': 2}, result={'result': 3})
    rows = narrow.client.state['delegations']['delegations']
    assert rows[0]['recovered_admission_id'] == 'exact-admission'
    assert 'recovered_admission_id' not in rows[1]


def test_only_proven_conflict_recomputes_and_unknown_commit_never_replays(narrow, monkeypatch):
    monkeypatch.setattr('persistence.aurora.coordination_cp.transaction.time.sleep', lambda _: None)
    narrow.client.conflicts = 1
    visits = []
    narrow.ledger.run(lambda state: visits.append(len(state.ledger['subagents'])), write=True)
    assert visits == [0, 0]
    assert len(narrow.client.calls) == 4
    narrow.client.calls.clear()
    narrow.client.unknown = True
    with pytest.raises(StoreUnavailable):
        narrow.ledger.run(lambda state: None, write=True)
    assert [path for path, _ in narrow.client.calls] == ['delegations/read', 'delegations/replace']


def test_closed_read_only_and_domain_escape_refuse_before_publication(narrow):
    narrow.parent.read_only = True
    with pytest.raises(PermanentStoreError):
        narrow.repo.mark_obligation_delivered(obligation_id='o')
    assert narrow.client.calls == []
    narrow.parent.read_only = False
    with pytest.raises(AttributeError):
        narrow.ledger.run(lambda state: state.authority, write=True)
    assert len(narrow.client.calls) == 1
    narrow.parent.close()
    with pytest.raises(StoreUnavailable):
        narrow.repo.has_owed_subagents()
    with pytest.raises(StoreUnavailable):
        narrow.repo.list_obligation_owners()
    assert len(narrow.client.calls) == 1


@pytest.mark.parametrize('mutation', [
    lambda state: state['delegations'].append(dict(delegation('d'), recovered_admission_id=1)),
    lambda state: state['delegations'].extend([delegation('d'), delegation('d')]),
    lambda state: state['subagents'].append({}),
])
def test_invalid_rows_refuse_without_replace(narrow, mutation):
    mutation(narrow.client.state['delegations'])
    with pytest.raises(PermanentStoreError):
        narrow.repo.has_replayable_completions()
    assert len(narrow.client.calls) == 1
