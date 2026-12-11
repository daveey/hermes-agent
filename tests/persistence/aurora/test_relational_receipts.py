"""Relational receipt adapter: scoped wire contract and no write replay."""
from unittest.mock import Mock

import pytest

from hermes_cli.control_plane import ControlPlaneError
from persistence.aurora._transport import AuroraTransport
from persistence.aurora.coordination_cp.relational_receipts import PREFIX, RelationalReceipts
from persistence.aurora.coordination_cp.transaction import Owner
from persistence.aurora.coordination_cp.transport import PhysicalTransport
from persistence.core.errors import CapabilityUnsupported, PersistenceError, PermanentStoreError

OWNER = Owner('a' * 32, '/fixture/home')


@pytest.fixture
def setup():
    client = Mock()
    transport = PhysicalTransport(AuroraTransport(client=client), OWNER)
    return client, transport, RelationalReceipts(transport, OWNER)


def test_read_publication_cas_delete_and_page_use_exact_owner(setup):
    client, _, receipts = setup
    client.request.return_value = {'receipt': 'raw'}
    assert receipts.read('logical') == 'raw'
    client.request.assert_called_with('GET', PREFIX + '/logical', query=OWNER.wire(), body=None)
    client.request.return_value = {'receipt': 'raw', 'created': True}
    assert receipts.publish('logical', 'raw') is True
    client.request.assert_called_with('PUT', PREFIX + '/logical', query={}, body={
        **OWNER.wire(), 'receipt': 'raw', 'expected_receipt': None})
    client.request.return_value = {'receipt': 'new', 'created': False}
    assert receipts.publish('logical', 'new', expected_receipt='raw') is False
    assert client.request.call_args.kwargs['body']['expected_receipt'] == 'raw'
    client.request.return_value = {'deleted': True}
    assert receipts.delete('logical', expected_receipt='new') is True
    client.request.assert_called_with('DELETE', PREFIX + '/logical', query={}, body={
        **OWNER.wire(), 'expected_receipt': 'new'})
    client.request.return_value = {'items': [{'session_id': 'logical', 'receipt': 'raw'}], 'next_cursor': 'logical'}
    assert receipts.page(limit=1) == ([('logical', 'raw')], 'logical')
    client.request.return_value = {'items': [], 'next_cursor': None}
    assert receipts.page(after='logical', limit=1) == ([], None)
    client.request.assert_called_with('GET', PREFIX, body=None, query={**OWNER.wire(), 'after': 'logical', 'limit': 1})


def test_atomic_adoption_uses_typed_owner_cut_and_exact_receipt(setup):
    client, _, receipts = setup
    observation = {'source': {'receipt': 'old', 'adopted_lineage': None, 'sessions': []}, 'cut': 'a' * 64}
    client.request.return_value = observation
    assert receipts.adoption_read('logical', epoch=7) == observation
    client.request.assert_called_with('POST', PREFIX + '/logical/adoption/read', query={},
                                      body={**OWNER.wire(), 'epoch': 7})
    ack = {'receipt': 'new', 'target_session_id': 'child', 'runtime_revision': 2}
    client.request.return_value = ack
    assert receipts.adopt('logical', epoch=7, receipt='new', expected_receipt='old',
                          expected_cut=observation['cut']) == ack
    client.request.assert_called_with('POST', PREFIX + '/logical/adoption', query={}, body={
        **OWNER.wire(), 'epoch': 7, 'receipt': 'new', 'expected_receipt': 'old', 'expected_cut': 'a' * 64})


def test_genuine_absence_is_not_transport_or_permission_failure(setup):
    client, _, receipts = setup
    client.request.side_effect = ControlPlaneError('missing', status=404)
    assert receipts.read('logical') is None
    for status in (401, 409, None):
        client.request.reset_mock()
        client.request.side_effect = ControlPlaneError('refused', status=status)
        with pytest.raises(PersistenceError):
            receipts.read('logical')
        assert client.request.call_count == (4 if status is None else 1)


@pytest.mark.parametrize('operation', ['publish', 'delete'])
@pytest.mark.parametrize('failure', ['unknown', 'malformed'])
def test_unknown_mutation_ack_never_retries_or_reads(setup, operation, failure):
    client, _, receipts = setup
    if failure == 'unknown':
        client.request.side_effect = ControlPlaneError('lost ACK', status=None)
    else:
        client.request.return_value = {'unexpected': True}
    with pytest.raises(PersistenceError):
        if operation == 'publish':
            receipts.publish('logical', 'raw', expected_receipt='old')
        else:
            receipts.delete('logical', expected_receipt='old')
    assert client.request.call_count == 1


@pytest.mark.parametrize('reply', [{}, {'receipt': None}, {'receipt': ''}, {'receipt': 'raw', 'extra': True}])
def test_malformed_reads_never_select_another_representation(setup, reply):
    client, _, receipts = setup
    client.request.return_value = reply
    with pytest.raises(PermanentStoreError):
        receipts.read('logical')
    assert client.request.call_count == 1


@pytest.mark.parametrize('reply', [
    {'items': {}, 'next_cursor': None},
    {'items': [{'session_id': 'a', 'receipt': 'r'}, {'session_id': 'a', 'receipt': 'r'}], 'next_cursor': None},
    {'items': [], 'next_cursor': 'a'},
    {'items': [{'session_id': 'a', 'receipt': 'r'}], 'next_cursor': 'b'},
    {'items': [{'session_id': 'a', 'receipt': ''}], 'next_cursor': None},
])
def test_page_schema_and_cursor_never_authorize_incomplete_inventory(setup, reply):
    client, _, receipts = setup
    client.request.return_value = reply
    with pytest.raises(PermanentStoreError):
        receipts.page()


@pytest.mark.parametrize('method,path', [
    ('POST', PREFIX + '/logical'), ('PUT', PREFIX), ('POST', '/v1/state/session-configs'),
    ('GET', PREFIX + '/logical/extra'), ('GET', PREFIX + '/'),
])
def test_allowlist_does_not_open_other_state_routes(setup, method, path):
    client, transport, _ = setup
    with pytest.raises(CapabilityUnsupported):
        transport.request(method, path, body=OWNER.wire(), query=OWNER.wire())
    client.request.assert_not_called()


@pytest.mark.parametrize('method', ['GET', 'PUT', 'DELETE'])
def test_foreign_owner_and_body_query_laundering_refuse_before_http(setup, method):
    client, transport, _ = setup
    foreign = OWNER.wire() | {'profile_home': '/foreign'}
    with pytest.raises(CapabilityUnsupported):
        transport.request(method, PREFIX + '/logical',
            body=OWNER.wire() if method == 'GET' else foreign,
            query=foreign if method == 'GET' else OWNER.wire())
    client.request.assert_not_called()


def test_closed_transport_refuses_before_network(setup):
    client, transport, receipts = setup
    transport.close()
    with pytest.raises(PersistenceError):
        receipts.read('logical')
    client.request.assert_not_called()
