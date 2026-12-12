"""Snapshot admission is a read refusal, not permission to replay a write."""
import copy
from types import SimpleNamespace

import pytest

from hermes_cli.control_plane import ControlPlaneError
from persistence.aurora._transport import AuroraTransport
from persistence.aurora.coordination_cp import graph_pages
from persistence.aurora.coordination_cp.transaction import CoordinationClient
from persistence.core.errors import PersistenceError, StoreUnavailable, TransientStoreError


@pytest.fixture
def wire(monkeypatch):
    calls, sleeps = [], []
    outcomes = []

    def request(method, path, **kwargs):
        calls.append((method, path, copy.deepcopy(kwargs['body'])))
        outcome = outcomes.pop(0)
        if isinstance(outcome, Exception):
            raise outcome
        return outcome

    transport = AuroraTransport(base_url='http://127.0.0.1:1')
    monkeypatch.setattr(transport, '_get_client', lambda: SimpleNamespace(request=request))
    monkeypatch.setattr(graph_pages, 'retry_sleep', sleeps.append)
    client = CoordinationClient(transport, SimpleNamespace(wire=lambda: {'install_id': 'i', 'profile_home': 'h'}))
    return client, outcomes, calls, sleeps


def busy(status=503, detail='snapshot_read_busy'):
    return ControlPlaneError('refused', status=status, detail={'detail': detail})


def test_batch_retries_same_pinned_request_without_restarting_collection(wire):
    client, outcomes, calls, sleeps = wire
    revisions = {'a': 7}
    outcomes.extend([busy(), busy(), {'revisions': revisions, 'pages': {}}])
    reply = graph_pages.read_page(client.graph_pages, 1e30, graph='worker', expected_revisions=revisions,
                                  tables=[{'table': 'authority.receipts', 'after': 256, 'limit': 256}])
    assert reply == {'revisions': revisions, 'pages': {}}
    assert len(calls) == 3 and calls[0] == calls[1] == calls[2]
    assert calls[0][1] == '/v1/coordination/worker-graph/pages'
    assert sleeps == [0.05, 0.1]


@pytest.mark.parametrize('path', ['worker-graph/pages', 'worker-graph/session-facts'])
def test_pages_and_session_facts_reads_share_bounded_admission_retry(wire, path):
    client, outcomes, calls, sleeps = wire
    outcomes.extend([busy(), {'rows': []}])
    assert graph_pages.read_page(lambda **body: client.call(path, **body), 1e30, expected_revisions=None) == {'rows': []}
    assert len(calls) == 2 and calls[0] == calls[1]
    assert sleeps == [0.05]


def test_public_collection_retains_page_pin_on_admission_refusal(wire, monkeypatch):
    client, outcomes, calls, sleeps = wire
    table = SimpleNamespace(domain='authority', label='receipts')
    monkeypatch.setattr(graph_pages, 'tables', lambda transaction: [table])
    revisions = {'authority': 7}
    def page(rows, cursor):
        result = {'rows': rows, 'next': cursor}
        return dict(revisions=revisions, pages={'authority.receipts': result})
    outcomes.extend([page([{'key': 'one'}], 1), busy(), page([{'key': 'two'}], None)])
    transaction = SimpleNamespace(client=client, path='worker-graph', domains=['authority'], _clocks=lambda value: value)
    result = graph_pages.read(transaction)
    assert result == dict(revisions=revisions, authority={'receipts': [{'key': 'one'}, {'key': 'two'}]})
    assert len(calls) == 3 and calls[1] == calls[2]
    assert calls[0][2]['expected_revisions'] is None
    assert calls[1][2]['expected_revisions'] == revisions
    assert sleeps == [0.05]


def test_exhaustion_preserves_last_typed_error_and_cause(wire):
    client, outcomes, calls, sleeps = wire
    errors = [busy(), busy(), busy()]
    outcomes.extend(errors)
    with pytest.raises(TransientStoreError) as caught:
        graph_pages.read_page(client.graph_pages, 1e30, graph='profile')
    assert caught.value.__cause__ is errors[-1]
    assert len(calls) == 3 and sleeps == [0.05, 0.1]


@pytest.mark.parametrize('error', [busy(503, 'other'), busy(502), busy(429), busy(409), busy(403),
                                  busy(None), busy(503, {'reason': 'snapshot_read_busy'})])
def test_only_exact_admission_refusal_retries(wire, error):
    client, outcomes, calls, sleeps = wire
    outcomes.append(error)
    with pytest.raises(PersistenceError):
        graph_pages.read_page(client.graph_pages, 1e30, graph='worker')
    assert len(calls) == 1 and sleeps == []


@pytest.mark.parametrize('status', [404, 410])
def test_absent_batch_route_never_falls_back_to_sunset_route(wire, status):
    client, outcomes, calls, sleeps = wire
    outcomes.append(busy(status))
    transaction = SimpleNamespace(client=client, path='worker-graph',
                                  domains=['metadata', 'authority', 'ledger', 'workers'])
    with pytest.raises(PersistenceError):
        graph_pages.read(transaction)
    assert len(calls) == 1 and sleeps == []
    assert calls[0][1] == '/v1/coordination/worker-graph/pages'


def test_unknown_patch_is_not_retried(wire):
    client, outcomes, calls, sleeps = wire
    outcomes.append(busy())
    with pytest.raises(TransientStoreError):
        client.call('worker-graph/patch', changes=[])
    assert len(calls) == 1 and sleeps == []


def test_collection_deadline_prevents_retry(wire, monkeypatch):
    client, outcomes, calls, sleeps = wire
    outcomes.append(busy())
    clock = iter([0, 1])
    monkeypatch.setattr(graph_pages, 'time', SimpleNamespace(monotonic=lambda: next(clock)))
    with pytest.raises(StoreUnavailable, match='deadline'):
        graph_pages.read_page(client.graph_pages, 0.5)
    assert len(calls) == 1 and sleeps == []


def test_request_budget_prevents_sleep_and_retry(wire, monkeypatch):
    from persistence.core import read_budget
    client, outcomes, calls, sleeps = wire
    outcomes.append(busy())
    monkeypatch.setattr(graph_pages, 'retry_sleep', read_budget.retry_sleep)
    with read_budget.read_budget(0.001), pytest.raises(StoreUnavailable, match='deadline'):
        graph_pages.read_page(client.graph_pages, 1e30)
    assert len(calls) <= 1 and sleeps == []
