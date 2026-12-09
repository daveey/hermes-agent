"""Fresh conditional transport reads: ownership, bounds, errors and detachment."""
import copy
import threading
from types import MappingProxyType, SimpleNamespace

import pytest

from hermes_cli.control_plane import ControlPlaneError
from persistence.aurora._runtime_physical import observation
from persistence.aurora._transport import AuroraTransport
from persistence.aurora.coordination_cp.conditional_observations import ConditionalObservations, ROOT, ROUTES
from persistence.aurora.coordination_cp.session_records import SessionRecords
from persistence.aurora.coordination_cp.transaction import Owner
from persistence.core.errors import PersistenceError
from tests.persistence.aurora.test_session_records_physical import row, wire

OWNER = dict(install_id='b' * 32, profile_home='/physical/home')
PATH = ROOT + 'sessions/original-cells/records/read'


class Peer:
    base_url = 'http://fixture'

    def __init__(self):
        self.requests = []
        self.version = 1
        self.value = wire([row('sid')])
        self.error = None
        self.override = None

    def request(self, method, path, *, body, **kwargs):
        self.requests.append((path, copy.deepcopy(body)))
        if self.error:
            raise ControlPlaneError('controlled', status=self.error, detail={'detail': {'reason': 'owner_mismatch'}})
        if self.override is not None:
            return copy.deepcopy(self.override)
        token = str(self.version)
        if path in ROUTES.values():
            if body.get('token') == token:
                return dict(not_modified=True, token=token)
            return dict(not_modified=False, token=token, value=copy.deepcopy(self.value))
        return copy.deepcopy(self.value)


@pytest.fixture
def peer():
    return Peer()


def test_public_reader_uses_fresh_validation_and_detaches(peer):
    transport = AuroraTransport(client=peer)
    ctx = SimpleNamespace(transport=transport, coordination_owner=Owner(**OWNER))
    assert SessionRecords(ctx, 'sid').list_row('sid').title is None
    first = transport.request('POST', PATH, body=OWNER | dict(session_id='sid'))
    first['sessions'].clear()
    assert SessionRecords(ctx, 'sid').list_row('sid').session_id == 'sid'
    assert all(path == ROUTES[PATH] for path, _ in peer.requests)
    assert [body['token'] for _, body in peer.requests] == [None, '1', '1']
    peer.version += 1
    peer.value = wire([row('sid', title='new')])
    assert SessionRecords(ctx, 'sid').list_row('sid').title == 'new'


@pytest.mark.parametrize('status', [401, 403, 409, 422, 500, 503, None])
def test_failure_never_returns_retained_value_and_forgets_token(peer, status):
    transport = AuroraTransport(client=peer)
    transport.request('POST', PATH, body=OWNER)
    if status is None:
        peer.override = dict(not_modified=True, token='wrong')
    else:
        peer.error = status
    with pytest.raises(PersistenceError):
        transport.request('POST', PATH, body=OWNER)
    peer.error = peer.override = None
    transport.request('POST', PATH, body=OWNER)
    assert peer.requests[-1][1]['token'] is None


@pytest.mark.parametrize('change', [dict(session_id='other'), dict(allow_typed_legacy=True), dict(install_id='c'*32), dict(profile_home='/other')])
def test_request_owner_and_options_do_not_share_tokens(peer, change):
    transport = AuroraTransport(client=peer)
    body = OWNER | dict(session_id='sid')
    transport.request('POST', PATH, body=body)
    transport.request('POST', PATH, body=body | change)
    assert peer.requests[-1][1]['token'] is None


def test_endpoint_and_transport_are_distinct(peer):
    a, b = AuroraTransport(client=peer), AuroraTransport(client=peer)
    a.request('POST', PATH, body=OWNER)
    b.request('POST', PATH, body=OWNER)
    a.request('POST', ROOT + 'sessions/original-cells/records/hydrated/read', body=OWNER)
    assert all(body['token'] is None for _, body in peer.requests)


def test_old_server_only_definitive_404_negotiates_original(peer):
    original = peer.request
    def old(method, path, **kwargs):
        if path in ROUTES.values():
            peer.requests.append((path, kwargs['body']))
            raise ControlPlaneError('old route', status=404)
        return original(method, path, **kwargs)
    peer.request = old
    transport = AuroraTransport(client=peer)
    assert transport.request('POST', PATH, body=OWNER) == peer.value
    assert [path for path, _ in peer.requests] == [ROUTES[PATH], PATH]


@pytest.mark.parametrize('reply', [{}, dict(not_modified=True, token='x'), dict(not_modified=1, token='x'), dict(not_modified=False, token='x', value=[]), dict(not_modified=False, token='', value={}), dict(not_modified=False, token='x', value={}, extra=0)])
def test_malformed_envelopes_are_not_empty_successes(peer, reply):
    peer.override = reply
    with pytest.raises(PersistenceError):
        AuroraTransport(client=peer).request('POST', PATH, body=OWNER)


def test_cache_item_byte_bounds_eviction_and_close(peer):
    transport = AuroraTransport(client=peer)
    transport._observations = ConditionalObservations(max_items=1, max_bytes=1024 * 1024)
    transport.request('POST', PATH, body=OWNER)
    transport.request('POST', PATH, body=OWNER | dict(session_id='other'))
    transport.request('POST', PATH, body=OWNER)
    assert peer.requests[-1][1]['token'] is None
    transport._observations = ConditionalObservations(max_bytes=1)
    transport.request('POST', PATH, body=OWNER)
    transport.request('POST', PATH, body=OWNER)
    assert peer.requests[-1][1]['token'] is None
    transport.close()
    assert not transport._observations._entries
    count = len(peer.requests)
    with pytest.raises(PersistenceError):
        transport.request('POST', PATH, body=OWNER)
    assert len(peer.requests) == count


def test_disconnect_never_negotiates_legacy_or_keeps_token(peer):
    transport = AuroraTransport(client=peer)
    transport.request('POST', PATH, body=OWNER)
    original = peer.request
    def disconnect(method, path, **kwargs):
        peer.requests.append((path, kwargs['body']))
        raise ControlPlaneError('connection refused')
    peer.request = disconnect
    with pytest.raises(PersistenceError):
        transport.request('POST', PATH, body=OWNER)
    assert len(peer.requests) == 2
    peer.request = original
    transport.request('POST', PATH, body=OWNER)
    assert peer.requests[-1][1]['token'] is None


def test_replaced_underlying_client_and_url_cannot_share_token(peer):
    transport = AuroraTransport(client=peer)
    transport.request('POST', PATH, body=OWNER)
    peer.base_url = 'http://new-fixture'
    transport.request('POST', PATH, body=OWNER)
    assert peer.requests[-1][1]['token'] is None
    other = Peer()
    transport._client = other
    transport.request('POST', PATH, body=OWNER)
    assert other.requests[-1][1]['token'] is None


@pytest.mark.parametrize('keyword', ['query', 'headers'])
def test_mapping_inputs_are_normalized_before_cache_identity(peer, keyword):
    transport = AuroraTransport(client=peer)
    mapping = MappingProxyType({'X-Fixture': 'supported'})
    first = transport.request('POST', PATH, body=OWNER, **{keyword: mapping})
    assert transport.request('POST', PATH, body=OWNER, **{keyword: dict(mapping)}) == first
    assert peer.requests[-1][1]['token'] == '1'


def test_close_permanently_fences_inflight_cache_insertion(peer):
    entered, release = threading.Event(), threading.Event()
    original = peer.request
    def block(*args, **kwargs):
        entered.set()
        assert release.wait(5)
        return original(*args, **kwargs)
    peer.request = block
    transport = AuroraTransport(client=peer)
    results = []
    thread = threading.Thread(target=lambda: results.append(transport.request('POST', PATH, body=OWNER)))
    thread.start()
    try:
        assert entered.wait(5)
        transport.close()
        release.set()
        thread.join(5)
        assert not thread.is_alive() and results == [peer.value]
        assert transport._observations._entries == {} and transport._observations._bytes == 0
        with pytest.raises(PersistenceError):
            transport.request('POST', PATH, body=OWNER)
    finally:
        release.set()
        thread.join(5)
        assert not thread.is_alive()


def test_runtime_latest_also_revalidates_full_tuple(peer):
    peer.value = dict(revision=1, epoch=2, instance_id='native')
    ctx = SimpleNamespace(transport=AuroraTransport(client=peer), coordination_owner=Owner(**OWNER))
    assert observation(ctx) == peer.value
    assert observation(ctx) == peer.value
    assert peer.requests[-1][0] == ROOT + 'latest/conditional/read'
    peer.version += 1
    peer.value['epoch'] = 3
    assert observation(ctx)['epoch'] == 3
