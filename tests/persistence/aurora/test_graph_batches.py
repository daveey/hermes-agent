"""Bounded batched graph reads preserve the global revision cut and CAS writes."""
import copy

import pytest

from hermes_cli.control_plane import ControlPlaneError
from persistence.aurora._transport import AuroraTransport
from persistence.aurora.coordination_cp.transaction import CoordinationClient, GraphTransaction, Owner
from persistence.aurora.coordination_cp.profile_graph import ProfileTransaction
from persistence.core.errors import AuthorityRefusal, PermanentStoreError, StoreUnavailable, TransientStoreError
from tests.persistence.aurora.test_graph_pages import Client


class BatchedClient(Client):
    def __init__(self, profile=False, *, partial=False):
        super().__init__(profile)
        self.batches = []
        self.partial = partial
        self.batch_conflict = False

    def graph_pages(self, **body):
        self.batches.append(copy.deepcopy(body))
        if self.batch_conflict and len(self.batches) == 2:
            self.batch_conflict = False
            self.revisions['authority'] += 1
            raise AuthorityRefusal('revision_conflict') from ControlPlaneError('conflict', status=409)
        assert body['expected_revisions'] in (None, self.revisions)
        result = {}
        for item in body['tables'][:1] if self.partial else body['tables']:
            domain, label = item['table'].split('.')
            start = item['after'] or 0
            rows = self.state[domain][label][start:start+item['limit']]
            end = start + len(rows)
            result[item['table']] = dict(rows=copy.deepcopy(rows), next=end if end < len(self.state[domain][label]) else None)
        return dict(revisions=copy.deepcopy(self.revisions), pages=result)


@pytest.mark.parametrize('profile', [False, True])
def test_small_graph_uses_one_batch_and_exact_legacy_patch_ack(profile):
    client = BatchedClient(profile)
    tx = (ProfileTransaction if profile else GraphTransaction)(client, read_only=False, paginated=True)
    assert tx.run(lambda s: s.authority['epochs'][0]['epoch'], write=True) == 7
    assert len(client.batches) == 1
    assert len(client.batches[0]['tables']) == (18 if profile else 13)
    assert [path for path, _ in client.calls] == ['worker-graph/patch']
    assert all(clock == 1 for clock in client.revisions.values())


def test_omitted_tables_and_continuations_are_not_mistaken_for_complete():
    client = BatchedClient(partial=True)
    client.state['metadata']['entries'] = [dict(key=str(i), value='v') for i in range(300)]
    tx = GraphTransaction(client, read_only=False, paginated=True)
    assert tx.run(lambda s: len(s.metadata['entries']), write=False) == 300
    assert len(client.batches) == 14
    assert client.batches[1]['tables'][0]['after'] == 256
    assert all(body['expected_revisions'] == client.revisions for body in client.batches[1:])


def test_conflict_discards_entire_cut_and_unknown_write_does_not_replay():
    client = BatchedClient(partial=True)
    client.batch_conflict = True
    tx = GraphTransaction(client, read_only=False, paginated=True)
    assert tx.run(lambda s: s.authority['epochs'][0]['epoch'], write=False) == 7
    assert sum(b['expected_revisions'] is None for b in client.batches) == 2
    client.batches.clear()
    client.unknown = True
    with pytest.raises(StoreUnavailable, match='ack lost'):
        tx.run(lambda s: None, write=True)
    assert len(client.calls) == 1
    assert sum(b['expected_revisions'] is None for b in client.batches) == 1


@pytest.mark.parametrize('pages', [{}, {'foreign.table': dict(rows=[], next=None)},
    {'metadata.entries': dict(rows=[], next=True)}, {'metadata.entries': dict(rows=[], next=1)},
    {'metadata.entries': dict(rows='bad', next=None)}])
def test_malformed_batch_never_publishes(pages):
    client = BatchedClient()
    client.graph_pages = lambda **body: dict(revisions=client.revisions, pages=pages)
    tx = GraphTransaction(client, read_only=False, paginated=True)
    with pytest.raises(PermanentStoreError):
        tx.run(lambda s: None, write=True)
    assert not client.calls


@pytest.mark.parametrize('status', [404, 403, 503, None])
def test_real_transport_falls_back_only_for_definitively_absent_route(status):
    class Wire:
        def request(self, method, path, **kwargs):
            raise ControlPlaneError('wire failure', status=status)
    client = CoordinationClient(AuroraTransport(Wire()), Owner('a'*32, '/isolated/profile'))
    if status == 404:
        assert client.graph_pages(tables=[dict(table='metadata.entries')]) is None
    else:
        with pytest.raises((AuthorityRefusal, TransientStoreError, StoreUnavailable)):
            client.graph_pages(tables=[dict(table='metadata.entries')])
