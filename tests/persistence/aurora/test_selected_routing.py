"""Client ownership, ACK custody and bounded CAS for selected physical routing."""
import copy
import json

import pytest

from hermes_cli.control_plane import ControlPlaneError
from persistence.aurora.coordination_cp.profile_graph import ProfileTransaction
from persistence.aurora.coordination_cp.routing import CPRouting
from persistence.core.errors import AuthorityRefusal, PermanentStoreError, StoreUnavailable


class Client:
    def __init__(self, failure=None):
        self.calls = []
        self.failure = failure
        self.snapshot = dict(revision=7, receipts=[], targets=[], peers=[],
            epochs=[dict(singleton=1, epoch=605, instance_id='physical')],
            routing=[dict(scope='s', session_key='key', updated_at=1.,
                entry_json=json.dumps(dict(session_id='selected', session_key='key')))])

    def call(self, path, **body):
        self.calls.append((path, body))
        if path == 'authority/read':
            return copy.deepcopy(self.snapshot)
        assert path == 'routing/replace-selected'
        assert body['epoch'] == 605
        assert body['selected'] == {'selected': 'key'}
        if self.failure is not None:
            failure, self.failure = self.failure, None
            if isinstance(failure, BaseException):
                raise failure
            return failure
        return dict(revision=7, changed=False)


def publish(client, *, epoch=605, entries=None, selected=None):
    transaction = ProfileTransaction(client, read_only=False, preserve_epoch=True)
    try:
        return CPRouting(transaction).replace_selected_routing_entries(
            entries if entries is not None else {'key': client.snapshot['routing'][0]['entry_json']},
            selected=selected if selected is not None else {'selected': 'key'}, epoch=epoch, routing_scope='s')
    finally:
        transaction.close()


def test_actual_physical_epoch_and_only_selected_payload():
    client = Client()
    assert publish(client) == set()
    assert [path for path, _ in client.calls] == ['authority/read', 'routing/replace-selected']
    assert client.calls[1][1]['expected_revision'] == 7
    client.calls.clear()
    with pytest.raises(AuthorityRefusal, match='stale_epoch'):
        publish(client, epoch=1717)
    assert [path for path, _ in client.calls] == ['authority/read']


@pytest.mark.parametrize('failure', [StoreUnavailable('lost ACK'), {'revision': 8, 'changed': False},
    {'revision': True, 'changed': False}, {'revision': 7, 'changed': 0}, {'revision': 7}])
def test_unknown_or_invalid_ack_never_repeats_read_or_write(failure):
    client = Client(failure)
    with pytest.raises((StoreUnavailable, PermanentStoreError)):
        publish(client)
    assert [path for path, _ in client.calls] == ['authority/read', 'routing/replace-selected']


def test_only_proven_revision_conflict_recomputes(monkeypatch):
    from persistence.aurora.coordination_cp import transaction
    monkeypatch.setattr(transaction.time, 'sleep', lambda seconds: None)
    conflict = AuthorityRefusal('revision_conflict')
    conflict.__cause__ = ControlPlaneError('definitive CAS rollback', status=409)
    client = Client(conflict)
    assert publish(client) == set()
    assert [path for path, _ in client.calls] == ['authority/read', 'routing/replace-selected'] * 2
    client = Client(AuthorityRefusal('revision_conflict'))
    with pytest.raises(AuthorityRefusal):
        publish(client)
    assert len(client.calls) == 2


@pytest.mark.parametrize('selected,entries', [({}, {}), ({'selected': 'key', 'other': 'key'}, {}),
    ({'selected': 'key'}, {'foreign': '{}'}), ({'selected': ''}, {}),
    ({'selected': 'key'}, {'key': '{"session_id":"hidden","session_id":"selected","session_key":"key"}'})])
def test_bad_selection_refuses_before_transport(selected, entries):
    client = Client()
    with pytest.raises((PermanentStoreError, AuthorityRefusal)):
        publish(client, selected=selected, entries=entries)
    assert client.calls == []
