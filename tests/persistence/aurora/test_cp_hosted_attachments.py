"""Attachment caller protocol against OWNED HTTP, not deployed CP acceptance.

The matching typed CP byte primitive is still a prerequisite. This fixture
executes its proposed atomic sidecar contract; it is not server implementation
or PostgreSQL proof. Both complete public attachment consumer files run here.
The reference-only physical-file seams have separate CP-specific cases below.
"""
from __future__ import annotations

import base64
import copy
import hashlib
import inspect
import json

import pytest

from persistence.aurora.coordination_cp import hosted_attachments as implementation
from persistence.aurora.coordination_cp.hosted_attachment_bytes import HostedAttachmentTransaction
from persistence.aurora.coordination_cp.hosted_attachments import CPHostedRoomAttachments
from persistence.core.errors import PersistenceError
from persistence.gateway.hosted_rooms import AttachmentIntegrityError, AttachmentNotFoundError, HostedRoomAttachmentRepository
from tests._fixtures.persistence_sqlite.gateway.hosted_room_attachments import SQLiteHostedRoomAttachmentRepository
from tests.contracts.gateway import test_hosted_room_attachments_contract as writes
from tests.contracts.gateway import test_hosted_room_attachments_reads_contract as reads
from tests.contracts.gateway import test_hosted_room_log_contract as log
from tests.persistence.aurora import test_cp_hosted_graph as graph, test_cp_hosted_rooms as rooms

isolated_cp = graph.isolated_cp
cp = graph.cp
room_backend = rooms.backend


def cases(modules=(writes, reads)):
    result = []
    for module in modules:
        for name, fn in vars(module).items():
            if not name.startswith('test_'):
                continue
            variants = [{}]
            for mark in getattr(fn, 'pytestmark', []):
                if mark.name == 'parametrize':
                    names = mark.args[0]
                    names = [item.strip() for item in names.split(',')] if isinstance(names, str) else names
                    variants = [{**old, **dict(zip(names, values if len(names) > 1 else (values,), strict=True))}
                                for old in variants for values in mark.args[1]]
            result.extend((name+str(index), fn, values) for index, values in enumerate(variants))
    return result


CASES = cases()


@pytest.fixture
def backend(cp, room_backend, monkeypatch):
    monkeypatch.setattr(implementation, '_STARTED', set())
    cp.blobs = {('a', 'profile'): {}, ('b', 'profile'): {}, ('shared', 'shared'): {}}
    cp.before_blob = None
    cp.byte_reply = None
    cp.attachment_requests = []
    cp.attachment_replace_reply = None
    cp.before_attachment_replace = None
    def extension(handler, body):
        path = handler.path
        if '/hosted-attachments/' not in path:
            return False
        assert body.pop('install_id') == 'a'*32
        home, placement = body.pop('profile_home'), body.pop('placement')
        name = 'a' if home == '/fixture' else 'b'
        cp.attachment_requests.append((path, copy.deepcopy(body)))
        target = cp.shared if placement == 'shared' else cp.profiles[home]['hosted']
        key = ('shared' if placement == 'shared' else name, placement)
        blobs = cp.blobs[key]
        revision = cp.shared_revision if placement == 'shared' else cp.profiles[home]['revisions']['hosted']
        if path.endswith('/blob'):
            row = next((r for r in target['hosted_room_attachment_blobs'] if r['blob_id'] == body['blob_id']), None)
            data = blobs.get(body['blob_id'])
            if row is None or data is None:
                reply = 404, {}
            else:
                offset, length = body['offset'], body['length']
                response_data = data if length is None else data[offset:offset+length]
                reply = 200, dict(blob_id=row['blob_id'], size=len(data), sha256=row['sha256'],
                                  data_base64=base64.b64encode(response_data).decode())
            if cp.before_blob is not None:
                cp.before_blob()
            reply = cp.byte_reply or reply
        else:
            assert path.endswith('/replace')
            cp.replaces += 1
            if cp.before_attachment_replace is not None:
                cp.before_attachment_replace(cp, body)
            revision = cp.shared_revision if placement == 'shared' else cp.profiles[home]['revisions']['hosted']
            if body['expected_revision'] != revision:
                reply = 409, {'detail': {'reason': 'revision_conflict'}}
            else:
                proposed, byte_cut = copy.deepcopy(body['snapshot']), copy.deepcopy(blobs)
                for blob in body['new_blobs']:
                    raw = base64.b64decode(blob['data_base64'], validate=True)
                    assert blob['blob_id'] not in byte_cut or byte_cut[blob['blob_id']] == raw
                    byte_cut[blob['blob_id']] = raw
                for row in proposed['hosted_room_attachment_blobs']:
                    old = next((r for r in target['hosted_room_attachment_blobs'] if r['blob_id'] == row['blob_id']), None)
                    if old is None or any(old[k] != row[k] for k in ('sha256', 'size')):
                        raw = byte_cut[row['blob_id']]
                        assert row['size'] == len(raw) and row['sha256'] == hashlib.sha256(raw).hexdigest()
                live = {row['blob_id'] for row in proposed['hosted_room_attachment_blobs']}
                cp.blobs[key] = {blob_id: raw for blob_id, raw in byte_cut.items() if blob_id in live}
                if placement == 'shared':
                    cp.shared, cp.shared_revision = proposed, revision+1
                else:
                    cp.profiles[home]['hosted'] = proposed
                    cp.profiles[home]['revisions']['hosted'] += 1
                reply = 200, {'revision': revision+1}
            reply = cp.attachment_replace_reply or reply
        status, payload = reply
        if status == 0:
            handler.close_connection = True
            handler.connection.close()
        else:
            encoded = json.dumps(payload).encode()
            handler.send_response(status)
            handler.send_header('Content-Type', 'application/json')
            handler.send_header('Content-Length', str(len(encoded)))
            handler.end_headers()
            handler.wfile.write(encoded)
        return True
    cp.extension = extension
    for name, client in (('a', cp.client), ('b', cp.other_client)):
        profile = HostedAttachmentTransaction(client, placement='profile', read_only=False)
        shared = HostedAttachmentTransaction(client, placement='shared', read_only=False)
        room_backend.open(name).hosted_room_attachments = CPHostedRoomAttachments(profile, shared)
    return room_backend


@pytest.mark.parametrize('name,case,options', CASES, ids=[item[0] for item in CASES])
def test_two_complete_public_attachment_consumer_files(cp, backend, name, case, options):
    args = dict(backend=backend, scope_a='a', scope_b='b', **options)
    case(**{key: args[key] for key in inspect.signature(case).parameters})


def test_all_attachment_public_signatures(cp):
    for contract in (HostedRoomAttachmentRepository, SQLiteHostedRoomAttachmentRepository):
        for name, fn in vars(contract).items():
            if name.startswith('_') or not callable(fn):
                continue
            expected = inspect.signature(fn)
            actual = inspect.signature(getattr(CPHostedRoomAttachments, name))
            assert list(actual.parameters) == list(expected.parameters), name
            for key, param in expected.parameters.items():
                assert actual.parameters[key].kind == param.kind, (name, key)
                assert actual.parameters[key].default == param.default, (name, key)


def published(backend):
    store = backend.open('a')
    reads._room(store)
    meta = reads._put(store)
    reads._commit(store, [meta], viewer=True, hold=True)
    reads._publish(store, [meta])
    return store, meta


@pytest.mark.parametrize('move', ['room', 'row', 'quarantine', 'fence'])
def test_viewer_rechecks_real_cp_authorization_after_byte_io(cp, backend, move):
    store, meta = published(backend)
    def revoke():
        cp.before_blob = None
        if move == 'room':
            store.hosted_rooms.disband_room(placement='profile', room_id='room', expected_gateway_id='gw', expected_epoch=1, now=135)
        elif move == 'row':
            store.hosted_room_attachments._profile.run(lambda state: state.hosted['hosted_room_attachments'][0].update(created_at=111.), write=True)
        elif move == 'quarantine':
            cp.profile['hosted']['hosted_room_quarantine'] = [dict(room_id='room')]
        else:
            cp.profile['hosted']['hosted_room_disband_fences'] = [dict(room_id='room')]
    cp.before_blob = revoke
    # Optional source fence tables have no primary producer/schema. An unknown
    # field is refused at decode, not silently treated as an empty fence.
    with pytest.raises(PersistenceError if move in ('quarantine', 'fence') else AttachmentNotFoundError):
        reads._viewer(store, meta)


@pytest.mark.parametrize('damage', ['digest', 'size', 'missing', 'base64'])
def test_full_byte_verification_on_replay_dedupe_commit_and_read(cp, backend, damage):
    store = backend.open('a')
    writes._room(store)
    meta = writes._put(store)
    writes._commit(store, [writes._entry(meta)])
    (blob_id,) = cp.blobs[('a', 'profile')]
    if damage == 'missing':
        del cp.blobs[('a', 'profile')][blob_id]
    elif damage == 'base64':
        row = cp.profile['hosted']['hosted_room_attachment_blobs'][0]
        cp.byte_reply = 200, dict(blob_id=blob_id, size=row['size'], sha256=row['sha256'], data_base64='%%%')
    else:
        cp.blobs[('a', 'profile')][blob_id] = b'jello' if damage == 'digest' else b'hell'
    before = copy.deepcopy(cp.profile)
    for call in (lambda: writes._put(store), lambda: writes._put(store, 'up-2'),
                 lambda: writes._commit(store, [writes._entry(meta)]), lambda: writes._read(store, meta)):
        with pytest.raises(AttachmentIntegrityError):
            call()
    # Original put's prefatory prune commits even when subsequent byte verification fails.
    assert cp.profile['hosted'] == before['hosted']


def test_range_does_not_hash_but_fences_size(cp, backend):
    store = backend.open('a')
    writes._room(store)
    meta = writes._put(store)
    writes._commit(store, [writes._entry(meta)])
    (blob_id,) = cp.blobs[('a', 'profile')]
    cp.blobs[('a', 'profile')][blob_id] = b'jello'
    assert store.hosted_room_attachments.read_range(placement='profile', room_id='room', attachment_id=meta['attachment_id'],
        recipient_member_id='m1', event_id='e1', offset=0, length=2, now=140).data == b'je'
    cp.blobs[('a', 'profile')][blob_id] = b'hell'
    with pytest.raises(AttachmentIntegrityError):
        store.hosted_room_attachments.read_range(placement='profile', room_id='room', attachment_id=meta['attachment_id'],
            recipient_member_id='m1', event_id='e1', offset=0, length=2, now=140)


def test_lost_atomic_byte_reply_is_not_replayed(cp, backend):
    store = backend.open('a')
    writes._room(store)
    store.hosted_room_attachments.prepare(placement='profile', now=105)
    seen = cp.replaces
    def lose(state, body):
        if body['new_blobs']:
            state.attachment_replace_reply = 0, {}
    cp.before_attachment_replace = lose
    with pytest.raises(PersistenceError):
        writes._put(store)
    assert cp.replaces == seen+2  # original prune, then one uncertain publication
    assert len(cp.profile['hosted']['hosted_room_attachments']) == 1
    assert list(cp.blobs[('a', 'profile')].values()) == [b'hello']


@pytest.mark.parametrize('kind', ['readonly', 'closed', 'unready'])
def test_write_refusals_touch_no_bytes_or_sqlite(cp, backend, kind):
    repo = backend.open('a').hosted_room_attachments
    if kind == 'readonly':
        repo._profile.read_only = True
    elif kind == 'closed':
        repo._profile.close()
    else:
        cp.read_reply = 409, {'detail': {'reason': 'storage_unavailable'}}
    with pytest.raises(PersistenceError):
        repo.put(placement='profile', room_id='room', upload_id='up', kind='file', name='a', mime='text/plain', data=b'x', now=1)
    assert cp.blobs[('a', 'profile')] == {} and cp.replaces == 0

LOG_CASES = cases((log,))


@pytest.mark.parametrize('name,case,options', LOG_CASES, ids=[item[0] for item in LOG_CASES])
def test_complete_room_log_consumer_with_real_attachment_repo(cp, backend, name, case, options):
    args = dict(backend=backend, scope_a='a', scope_b='b', **options)
    case(**{key: args[key] for key in inspect.signature(case).parameters})


@pytest.mark.parametrize('where', ['blob', 'replace'])
def test_exact_integrity_wire_reason_is_typed_and_not_replayed(cp, backend, where):
    store, meta = published(backend)
    seen = cp.replaces
    if where == 'blob':
        cp.byte_reply = 409, {'detail': {'reason': 'attachment_integrity'}}
        call = lambda: reads._read(store, meta)
    else:
        cp.attachment_replace_reply = 409, {'detail': {'reason': 'attachment_integrity'}}
        call = lambda: store.hosted_room_attachments.abort_message_commit(placement='profile', room_id='room',
            event_id='e1', attachment_ids=[meta['attachment_id']], now=140)
    with pytest.raises(AttachmentIntegrityError):
        call()
    assert cp.replaces == seen+int(where == 'replace')


@pytest.mark.parametrize('destination', ['absent', 'matching'])
def test_scoped_shared_import_requires_existing_destination_blob_custody(cp, backend, destination):
    # The original _copy_rows(..., only=...) intentionally excludes roomless
    # blob rows. A missing blob FK refuses the complete import; a pre-existing
    # matching row is retained, not cloned/re-keyed or refcount-incremented.
    store = backend.open('a')
    store.hosted_rooms.create_room(placement='shared', room_id='source', name='Source', members=[],
                                  authority_gateway_id='old', now=1)
    store.hosted_room_attachments.put(placement='shared', room_id='source', upload_id='upload', kind='file',
                                     name='a.txt', mime='text/plain', data=b'hello', now=2)
    blob = copy.deepcopy(cp.shared['hosted_room_attachment_blobs'][0])
    if destination == 'matching':
        cp.profile['hosted']['hosted_room_attachment_blobs'].append(copy.deepcopy(blob))
        cp.blobs[('a', 'profile')][blob['blob_id']] = b'hello'
    before, source, source_revision = copy.deepcopy(cp.profile), copy.deepcopy(cp.shared), cp.shared_revision
    call = lambda: store.hosted_rooms.import_fenced_rooms(epoch=None, room_ids={'source'}, owner='alice',
        local_gateway_id='new', handoff_gateway_id='old', now=3)
    if destination == 'absent':
        with pytest.raises(PersistenceError):
            call()
        assert cp.profile == before
        assert store.hosted_rooms.owner('source') is None
    else:
        assert call() == 1
        assert store.hosted_rooms.owner('source') == 'alice'
        assert cp.profile['hosted']['hosted_room_attachment_blobs'] == [blob]
        assert cp.profile['hosted']['hosted_room_attachments'][0]['blob_id'] == blob['blob_id']
        assert cp.blobs[('a', 'profile')][blob['blob_id']] == b'hello'
    assert cp.shared == source and cp.shared_revision == source_revision
