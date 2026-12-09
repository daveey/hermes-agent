"""CP hosted room operations, original contract consumers and atomic refusals.

Whole peer consumer is exercised separately. This standalone room/log subset
keeps reference-only/Aurora member-table cases explicit. The COMPLETE room-log
consumer, including every LOG_REMAINDER case, runs in test_cp_hosted_attachments.py
with the real CP attachment repository; the exclusions below are not skips from
that complete consumer run.
"""
from __future__ import annotations

import copy
import inspect

from types import SimpleNamespace

import pytest

from tests.persistence.aurora.legacy._hosted_rooms import AuroraHostedRooms
from persistence.aurora.coordination_cp import hosted_authority as auth, hosted_events as events
from persistence.aurora.coordination_cp.hosted_driver import CPHostedRoomDriver
from persistence.aurora.coordination_cp.hosted_graph import HostedGraphTransaction, HostedTransferTransaction, HostedPlacementTransaction
from persistence.aurora.coordination_cp.hosted_peers import CPHostedRoomPeers
from persistence.aurora.coordination_cp.hosted_rooms import CPHostedRooms
from persistence.aurora.coordination_cp.worker_state import epoch
from persistence.conversation.sessions import TitleConflict
from persistence.core.errors import AuthorityRefusal, FenceStale, PersistenceError
from persistence.gateway.hosted_rooms import HostedOwnerClaim, HostedRoomError, HostedRoomRefusal, HostedRoomRepository
from tests.contracts.gateway import test_hosted_rooms_contract as owners, test_hosted_room_log_contract as log
from tests.persistence.aurora import test_cp_hosted_graph as graph

isolated_cp = graph.isolated_cp
cp = graph.cp
# Standalone subset only: all LOG_REMAINDER cases run in the complete attachment
# consumer file. OWNER_REMAINDER names reference-only/Aurora-specific boundaries.
OWNER_REMAINDER = {
    'test_a_binding_that_dies_at_publication_leaves_nothing': 'reference-only failpoints; equivalent CP rollback case below',
    'test_label_room_session_titles_and_hides_one_row_under_the_epoch': 'SQLite sessions semantics differ from Aurora member table; exact Aurora cases below',
    'test_ensure_room_member_session_creates_one_hidden_room_row': 'same Aurora-specific member table boundary',
}
LOG_REMAINDER = {
    'test_append_event_refuses_message_attachments_that_are_not_committed': 'whole attachment consumer pending; direct fixed-row commitment proof below',
    'test_append_event_validates_the_published_manifest_and_requires_its_canonical_form': 'same attachment dependency',
    'test_append_event_retains_the_commitments_its_message_publishes': 'attachment byte custody repository pending',
    'test_append_event_refuses_a_message_whose_commitment_does_not_match': 'same attachment dependency',
    'test_append_event_checks_authority_and_cursor_before_attachments': 'same attachment dependency',
    'test_append_event_control_reserve_admits_a_gateway_notice_into_a_full_file': 'original fixture patches SQLite-only module constants',
    'test_disband_keeps_only_the_newest_tombstones': 'original fixture patches SQLite-only module constants',
    'test_read_events_stays_within_the_page_byte_budget': 'original fixture patches SQLite-only module constants',
}
CASES = [(name, fn) for module, excluded in ((owners, OWNER_REMAINDER), (log, LOG_REMAINDER))
         for name, fn in vars(module).items() if name.startswith('test_') and name not in excluded]


@pytest.fixture
def backend(cp):
    graphs = {'a': cp.graph, 'b': HostedGraphTransaction(cp.other_client, read_only=False)}
    transfers = {'a': cp.transfer, 'b': HostedTransferTransaction(cp.other_client, read_only=False)}
    placements = {'a': cp.single, 'b': HostedPlacementTransaction(cp.other_client, placement='profile', read_only=False)}
    stores = {name: SimpleNamespace(hosted_rooms=CPHostedRooms(tx, cp.shared_tx, transfers[name]),
                                   hosted_room_peers=CPHostedRoomPeers(placements[name], cp.shared_tx),
                                   hosted_room_driver=CPHostedRoomDriver(placements[name], cp.shared_tx))
              for name, tx in graphs.items()}
    def begin(scope, instance):
        def reduce(state):
            value = state.authority['epochs'][0]['epoch']+1 if state.authority['epochs'] else 1
            epoch(state, value, write=True)
            return value
        return graphs[scope].run(reduce, write=True)
    return SimpleNamespace(open=lambda scope: stores[scope], begin_epoch=begin)


@pytest.mark.parametrize('name,case', CASES, ids=[name for name, _ in CASES])
def test_existing_room_owner_and_log_consumers(cp, backend, name, case):
    values = dict(backend=backend, scope_a='a', scope_b='b')
    case(**{key: values[key] for key in inspect.signature(case).parameters})


def test_every_room_public_method_and_signature_present(backend):
    actual = type(backend.open('a').hosted_rooms)
    for contract in (AuroraHostedRooms, HostedRoomRepository):
        for name, fn in vars(contract).items():
            if name.startswith('_') or not callable(fn):
                continue
            signature = inspect.signature(getattr(actual, name))
            expected = inspect.signature(fn)
            assert list(signature.parameters) == list(expected.parameters), name
            for key, param in expected.parameters.items():
                assert signature.parameters[key].kind == param.kind, (name, key)
                assert signature.parameters[key].default == param.default, (name, key)


@pytest.mark.parametrize('operation', ['claim', 'create', 'import'])
def test_refused_higher_epoch_keeps_original_aurora_prefence(cp, backend, operation):
    rooms = backend.open('a').hosted_rooms
    rooms.create_room(placement='profile', room_id='r', name='Room', members=[], authority_gateway_id='gw', now=1)
    if operation == 'claim':
        call = lambda: rooms.claim_owner(epoch=5, room_id='r', actor='alice', owner=None)
    elif operation == 'create':
        call = lambda: rooms.create_room(placement='profile', room_id='r', name='Room', members=[], authority_gateway_id='gw',
                                         owner=HostedOwnerClaim(5, 'alice', None), now=2)
    else:
        # A duplicate room-scoped link is a real import refusal after prefence.
        from tests.contracts.gateway.test_hosted_room_peers_contract import _link
        peers = backend.open('a').hosted_room_peers
        for placement in ('profile', 'shared'):
            peers.upsert_room_link_record(placement=placement, record=_link('source'), max_links=10)
        rooms.create_room(placement='shared', room_id='source', name='Room', members=[], authority_gateway_id='gw', now=1)
        call = lambda: rooms.import_fenced_rooms(epoch=5, room_ids={'source'}, owner='alice', local_gateway_id='local', handoff_gateway_id='gw', now=2)
    with pytest.raises(PersistenceError):
        call()
    assert [r['epoch'] for r in cp.profile['authority']['epochs']] == [5]
    with pytest.raises(FenceStale):
        rooms.bind_transport(epoch=4, session_id='s', binding='{}')


@pytest.mark.parametrize('failure', ['budget', 'opaque'])
def test_import_original_evidence_guards_roll_back_all_room_owner_effects(cp, backend, monkeypatch, failure):
    from persistence.aurora.coordination_cp import hosted_work as work
    rooms = backend.open('a').hosted_rooms
    rooms.create_room(placement='shared', room_id='source', name='Room', members=[], authority_gateway_id='gw', now=1)
    if failure == 'opaque':
        cp.shared['hosted_room_work_records_invalid'].append(dict(evidence_id=1, source_table='old', room_id='source',
            revision=1, digest='old', record_json='opaque', target_install_id=None, route_generation=None, status=None, disposition='invalid'))
    else:
        cp.shared['hosted_room_work_records_source'].append(dict(room_id='source', revision=1, digest='d', record_json='{}',
            producer_gateway_id='gw', producer_epoch=1, disposition='current'))
        monkeypatch.setattr(work, 'MAX_STORE_ROWS', 0)
    before = copy.deepcopy(cp.profile)
    with pytest.raises(PersistenceError):
        rooms.import_fenced_rooms(epoch=None, room_ids={'source'}, owner='alice', local_gateway_id='local', handoff_gateway_id='gw', now=2)
    assert cp.profile == before


def test_aurora_member_sessions_not_fake_transcript_sessions(cp, backend):
    rooms = backend.open('a').hosted_rooms
    assert rooms.ensure_room_member_session(session_id='s', title='  Group:   alpha ') == 's'
    assert cp.profile['hosted']['hosted_room_member_sessions'][0]['title'] == 'Group: alpha'
    assert rooms.ensure_room_member_session(session_id='s', title='Group: alpha') == 's'
    with pytest.raises(HostedRoomRefusal):
        rooms.ensure_room_member_session(session_id='s', title='  Group:   alpha ')
    with pytest.raises(HostedRoomRefusal):
        rooms.ensure_room_member_session(session_id='other', title='Group: alpha')
    rooms.label_room_session(epoch=2, session_id='new', title='New')
    assert len(cp.profile['hosted']['hosted_room_member_sessions']) == 2
    rooms.label_room_session(epoch=2, session_id='new', title='Renamed')
    with pytest.raises(TitleConflict):
        rooms.label_room_session(epoch=2, session_id='new', title='Group: alpha')
    with pytest.raises(FenceStale):
        rooms.label_room_session(epoch=1, session_id='new', title='No')
    assert cp.profile['hosted']['hosted_room_member_sessions'][1]['title'] == 'Renamed'
    assert not hasattr(rooms, '_local') and not hasattr(rooms, '_store')


@pytest.mark.parametrize('domain', graph.HOSTED_DOMAINS)
def test_owner_create_conflict_rechecks_entire_cut_and_no_split_owner(cp, backend, domain):
    rooms = backend.open('a').hosted_rooms
    def compete(state, body):
        if state.replaces == 2:  # after the original separately committed prefence
            state.profile['revisions'][domain] += 1
            state.profile['authority']['receipts'].append({'key': auth.OWNER_PREFIX+'room', 'value': 'rival'})
    cp.before_replace = compete
    with pytest.raises(AuthorityRefusal):
        rooms.create_room(placement='profile', room_id='room', name='Room', members=[], authority_gateway_id='gw', owner=HostedOwnerClaim(1, 'alice', None), now=1)
    assert cp.reads == 3 and cp.replaces == 2
    assert cp.profile['hosted']['hosted_rooms'] == []
    assert rooms.owner('room') == 'rival'


def test_transfer_import_actual_public_boundary_preserves_source_and_known_ids(cp, backend):
    rooms = backend.open('a').hosted_rooms
    rooms.create_room(placement='shared', room_id='room', name='Room', members=[], authority_gateway_id='handoff', now=1)
    rooms.append_event(placement='shared', room_id='room', event_id='e', kind='message.user', actor={'kind': 'user', 'id': 'u'}, payload={'text': 'hello'}, authority_gateway_id='handoff', authority_epoch=1, now=2)
    source, source_clock = copy.deepcopy(cp.shared), cp.shared_revision
    assert rooms.fenced_room_ids(handoff_gateway_id='handoff') == frozenset({'room'})
    source_clock = cp.shared_revision  # historical fenced read is a write boundary
    assert rooms.import_fenced_rooms(epoch=1, room_ids={'room'}, owner='alice', local_gateway_id='local', handoff_gateway_id='handoff', now=3) == 1
    assert cp.shared == source and cp.shared_revision == source_clock
    assert rooms.owner('room') == 'alice'
    assert rooms.room_state(placement='profile', room_id='room')['authority_epoch'] == 2
    assert [r['kind'] for r in rooms.read_events(placement='profile', room_id='room')['events']] == ['message.user', 'authority.claimed']
    assert rooms.import_fenced_rooms(epoch=1, room_ids={'room'}, owner='other', local_gateway_id='other', handoff_gateway_id='handoff', now=4) == 0
    rooms.record_room_handoff(room_ids={'room'}, now=5)
    assert rooms.fenced_room_ids(handoff_gateway_id='handoff') == frozenset()
    assert rooms.handed_room_ids(handoff_gateway_id='handoff') == frozenset({'room'})


def test_transfer_conflict_refreshes_whole_source_before_import(cp, backend):
    rooms = backend.open('a').hosted_rooms
    rooms.create_room(placement='shared', room_id='room', name='Room', members=[], authority_gateway_id='gw', now=1)
    writes = cp.replaces
    def compete(state, body):
        if state.replaces == writes+1:
            state.shared_revision += 1
            state.shared['hosted_rooms'][0]['name'] = 'Changed'
    cp.before_replace = compete
    assert rooms.import_fenced_rooms(epoch=1, room_ids={'room'}, owner='alice', local_gateway_id='local', handoff_gateway_id='gw', now=2) == 1
    assert rooms.room_state(placement='profile', room_id='room')['name'] == 'Changed'


@pytest.mark.parametrize('kind', ['unknown', 'failed_reducer', 'readonly', 'unready'])
def test_public_room_owner_epoch_transition_rollback_and_no_sql(cp, backend, kind, monkeypatch):
    rooms = backend.open('a').hosted_rooms
    before = copy.deepcopy(cp.profile)
    if kind == 'unknown':
        cp.replace_reply = 0, {}
    elif kind == 'readonly':
        cp.graph.read_only = True
    elif kind == 'unready':
        cp.read_reply = 409, {'detail': {'reason': 'storage_unavailable'}}
    else:
        monkeypatch.setattr('persistence.aurora.coordination_cp.hosted_rooms.MAX_ACTIVE_ROOMS', 0)
    with pytest.raises((PersistenceError, HostedRoomError)):
        rooms.create_room(placement='profile', room_id='r', name='R', members=[], authority_gateway_id='gw', owner=HostedOwnerClaim(2, 'alice', None), now=1)
    if kind in ('readonly', 'unready'):
        assert cp.profile == before and cp.replaces == 0
    elif kind == 'failed_reducer':
        assert cp.profile['authority']['epochs'][0]['epoch'] == 2
        assert cp.profile['hosted']['hosted_rooms'] == []
        assert rooms.owner('r') is None
        assert cp.replaces == 1
    else:
        assert cp.reads == cp.replaces == 1
        assert cp.profile['authority']['epochs'][0]['epoch'] == 2
        assert rooms.owner('r') is None
        assert cp.profile['hosted']['hosted_rooms'] == []


def test_control_reserves_retention_and_page_byte_limits(cp, backend, monkeypatch):
    rooms = backend.open('a').hosted_rooms
    rooms.create_room(placement='profile', room_id='room', name='Room', members=[], authority_gateway_id='gw', now=1)
    monkeypatch.setattr(events, 'MAX_EVENTS_PER_ROOM', 0)
    kwargs = dict(placement='profile', room_id='room', event_id='e', kind='message.user', actor={'kind':'user','id':'u'}, payload={'text':'hi'}, authority_gateway_id='gw', authority_epoch=1, now=2)
    with pytest.raises(HostedRoomError, match='history limit'):
        rooms.append_event(**kwargs)
    rooms.append_event(**{**kwargs, 'actor': {'kind':'gateway','id':'gw'}, 'control_reserve': True})
    monkeypatch.setattr(events, 'MAX_LOG_PAGE_BYTES', 1)
    # Original SQL first filters candidates by their raw cumulative bytes, so
    # too-large first candidates return an empty page instead of being emitted.
    assert rooms.read_events(placement='profile', room_id='room')['events'] == []
    monkeypatch.setattr(events, 'MAX_DISBANDED_ROOM_TOMBSTONES', 0)
    rooms.disband_room(placement='profile', room_id='room', expected_gateway_id='gw', expected_epoch=1, now=3)
    assert cp.profile['hosted']['hosted_rooms'] == []
    assert cp.profile['hosted']['hosted_room_retired_ids'][0]['room_id'] == 'room'


@pytest.mark.parametrize('failure', ['missing', 'expired', 'wrong_room', 'wrong_event', 'private', 'state', 'metadata', 'capacity', 'ok'])
def test_attachment_commitment_check_and_retention_share_event_cas(cp, backend, monkeypatch, failure):
    from persistence.gateway.hosted_rooms import EventAttachmentConflictError
    rooms = backend.open('a').hosted_rooms
    rooms.create_room(placement='profile', room_id='room', name='Room', members=[], authority_gateway_id='gw', now=1)
    identifier = 'att_'+'0'*32
    entry = dict(attachment_id=identifier, kind='file', name='a.txt', size=5, mime='text/plain')
    row = dict(**entry, upload_id='upload', room_id='room', event_id='e', sha256='a'*64, blob_id='blob',
               recipient_member_ids_json='["m"]', viewer_access=1, state='committed', created_at=1., updated_at=1., expires_at=10., catalog_name=None)
    changes = dict(expired={'expires_at': 2.}, wrong_room={'room_id':'other'}, wrong_event={'event_id':'other'},
                   private={'viewer_access':0}, state={'state':'uploaded'}, metadata={'name':'changed'})
    row.update(changes.get(failure, {}))
    if failure != 'missing':
        cp.profile['hosted']['hosted_room_attachment_blobs'].append(dict(blob_id='blob', sha256='a'*64, size=5, ref_count=1, created_at=1.))
        cp.profile['hosted']['hosted_room_attachments'].append(row)
    if failure == 'capacity':
        monkeypatch.setattr(events, 'MAX_EVENTS_PER_ROOM', 0)
    before = copy.deepcopy(cp.profile)
    def publish():
        return rooms.append_event(placement='profile', room_id='room', event_id='e', kind='message.user', actor={'kind':'user','id':'u'},
            payload={'text':'hi', 'attachments':[entry]}, authority_gateway_id='gw', authority_epoch=1, now=2)
    if failure == 'ok':
        assert publish()['seq'] == 1
        assert cp.profile['hosted']['hosted_room_attachments'][0]['expires_at'] is None
    else:
        with pytest.raises(HostedRoomError if failure == 'capacity' else EventAttachmentConflictError):
            publish()
        assert cp.profile == before