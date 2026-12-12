"""Explicit partial-create recovery uses retained new-row bytes, never inferred policy."""
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from persistence.aurora._base import Context
from persistence.aurora._binding_sessions import BindingSessions
from persistence.aurora._sessions import AuroraSessions
from persistence.aurora.coordination_cp.relational_bindings import RelationalBindings
from persistence.aurora.coordination_cp.transaction import Owner
from persistence.authority.bindings import local_session_id
from persistence.core.context import ProfileScope
from persistence.core.errors import AuthorityRefusal


@pytest.fixture
def candidate():
    home, principal, request = '/fixture', 'owner', 'request'
    sid = local_session_id(home, principal, request)
    route = 'agent:main:local:dm:'+sid
    raw = json.dumps(dict(profile_id=home, principal_id=principal, request_id=request,
        session_id=sid, route=route, lineage=[sid],
        entry=dict(session_id=sid, session_key=route, created_at='2026-01-01T00:00:00',
            updated_at='2026-01-01T00:00:00', origin=dict(platform='local', chat_id=sid, user_id=principal)),
        policy=dict(source='cli', cwd=None, model='fixture', request_json='{}')))
    return sid, raw


def test_materialization_retains_exact_explicit_policy(candidate):
    sid, raw = candidate
    value = json.loads(raw)
    calls = []
    def request(method, path, **kw):
        calls.append((method, path, kw))
        return {'session': None} if method == 'POST' else {'session': {'id': sid}}
    ctx = Context(SimpleNamespace(request=request), ProfileScope(profile_dir=Path('/fixture'), name='default'),
        False, coordination_owner=Owner('a'*32, '/fixture'), relational_receipts=True)
    binding = BindingSessions()
    binding._ctx = ctx
    assert binding._ensure_aurora_session(session_id=sid, receipt=value, entry=value['entry'], epoch=1)
    retained = calls[-1][2]['body']['metadata']['model_config']['_primary_creation_receipt_v1']
    assert json.loads(retained) == value
    assert len(calls) == 2  # owned absence, then one materialization; no hidden retries


@pytest.mark.parametrize('damage', [None, 'missing_policy', 'wrong_request', 'wrong_route'])
def test_only_explicit_same_request_can_finish_partial_create(candidate, monkeypatch, damage):
    sid, raw = candidate
    value = json.loads(raw)
    row = SimpleNamespace(session_key=value['route'], chat_id=sid, user_id='owner',
        model_config={} if damage == 'missing_policy' else {'_primary_creation_receipt_v1': raw})
    if damage == 'wrong_route':
        row.session_key = 'foreign'
    writes = []
    adapter = SimpleNamespace(read=lambda session_id: None,
        publish=lambda session_id, receipt: writes.append((session_id, receipt)))
    binding = object.__new__(RelationalBindings)
    binding._ctx = Context(None, ProfileScope(profile_dir=Path('/fixture'), name='default'), False,
        coordination_owner=Owner('a'*32, '/fixture'), relational_receipts=True)
    monkeypatch.setattr(binding, '_receipts', lambda **kw: adapter)
    reads = []
    def get(self, session_id):
        reads.append(session_id)
        return row
    monkeypatch.setattr(AuroraSessions, 'get', get)
    args = dict(principal_id='owner', request_id='wrong' if damage == 'wrong_request' else 'request',
                request_json='{}', client_request={})
    if damage is None:
        binding.recover_creation(sid, **args)
        assert writes == [(sid, raw)]
    else:
        with pytest.raises(AuthorityRefusal):
            binding.recover_creation(sid, **args)
        assert writes == []
    assert reads == [sid]


@pytest.mark.parametrize('same_request', [True, False])
def test_overlapping_reservations_publish_materialization_winner(monkeypatch, same_request):
    from persistence.authority.bindings import NewSessionBinding

    sid = local_session_id('/fixture', 'owner', 'request')
    route = 'agent:main:local:dm:' + sid
    def candidate(model, at):
        return NewSessionBinding(profile_id='/fixture', principal_id='owner', request_id='request',
            session_id=sid, route=route, created_source='cli',
            entry=dict(session_id=sid, session_key=route, created_at=at, updated_at=at,
                origin=dict(platform='local', chat_id=sid, user_id='owner')),
            policy=dict(source='cli', cwd=None, model=model, request_json=json.dumps({'model': model})))

    state = {'row': None, 'receipt': None}
    published = []
    contender = []
    repo = object.__new__(RelationalBindings)
    repo._ctx = Context(None, ProfileScope(profile_dir=Path('/fixture'), name='default'), False,
        coordination_owner=Owner('a'*32, '/fixture'), relational_receipts=True)
    def publish(session_id, raw):
        assert session_id == sid
        assert state['receipt'] in (None, raw)
        created = state['receipt'] is None
        state['receipt'] = raw
        published.append(raw)
        return created
    monkeypatch.setattr(repo, '_receipts', lambda **kw: SimpleNamespace(
        read=lambda session_id: state['receipt'], publish=publish))
    monkeypatch.setattr(AuroraSessions, 'get', lambda self, session_id: state['row'])
    def materialize(**kw):
        if state['row'] is not None:
            return False
        state['row'] = SimpleNamespace(session_key=route, chat_id=sid, user_id='owner',
            model_config={'_primary_creation_receipt_v1': json.dumps(kw['receipt'])})
        # First request's commit is visible, but its acknowledgement is delayed.
        second = candidate('A' if same_request else 'B', '2026-01-01T00:00:01')
        if same_request:
            contender.append(repo.reserve(epoch=1, binding=second, client_request={}, owner=None))
        else:
            with pytest.raises(AuthorityRefusal):
                repo.reserve(epoch=1, binding=second, client_request={}, owner=None)
            assert published == []
        return True
    monkeypatch.setattr(repo, '_ensure_aurora_session', materialize)
    result = repo.reserve(epoch=1, binding=candidate('A', '2026-01-01T00:00:00'), client_request={}, owner=None)
    assert result.binding.policy['model'] == 'A'
    assert published == [state['row'].model_config['_primary_creation_receipt_v1']]
    if same_request:
        assert contender[0].binding == result.binding
        assert contender[0].created and not result.created


def _legacy_binding(sid, legacy):
    from persistence.authority.bindings import NewSessionBinding
    route = 'agent:main:local:dm:' + sid
    return NewSessionBinding(profile_id='/fixture', principal_id='owner', request_id='legacy:' + sid,
        session_id=sid, route=route, created_source='cli', legacy_session_id=legacy, lineage=(sid,),
        entry=dict(session_id=sid, session_key=route, created_at='2026-01-01T00:00:00',
                   updated_at='2026-01-01T00:00:00', origin=dict(platform='local', chat_id=sid, user_id='owner')),
        policy=dict(source='cli', cwd=None, model='m', request_json='{}'))


def _legacy_repo(monkeypatch, *, row, stored=None):
    state = {'receipt': stored}
    published = []
    def publish(session_id, raw):
        published.append((session_id, raw))
        created = state['receipt'] is None
        state['receipt'] = state['receipt'] or raw
        return created
    repo = object.__new__(RelationalBindings)
    repo._ctx = Context(None, ProfileScope(profile_dir=Path('/fixture'), name='default'), False,
        coordination_owner=Owner('a'*32, '/fixture'), relational_receipts=True)
    monkeypatch.setattr(repo, '_receipts', lambda **kw: SimpleNamespace(
        read=lambda session_id: state['receipt'], publish=publish))
    monkeypatch.setattr(RelationalBindings, '_effective_session_ctx', lambda self: None, raising=False)
    monkeypatch.setattr(AuroraSessions, 'get', lambda self, session_id: row)
    return repo, published


def test_legacy_adoption_publishes_receipt_for_existing_row(monkeypatch):
    sid = 'local-' + 'b' * 64
    repo, published = _legacy_repo(monkeypatch, row=SimpleNamespace(session_id=sid))
    reserved = repo.reserve(epoch=1, binding=_legacy_binding(sid, sid), client_request={}, owner=None)
    assert reserved.created is True
    assert reserved.binding.legacy_session_id == sid and reserved.binding.session_id == sid
    assert [s for s, _ in published] == [sid]
    # an exact retry reads the stored receipt and never republishes
    again = repo.reserve(epoch=1, binding=_legacy_binding(sid, sid), client_request={}, owner=None)
    assert again.created is False and len(published) == 1


def test_legacy_adoption_never_creates_a_missing_row(monkeypatch):
    sid = 'local-' + 'c' * 64
    repo, published = _legacy_repo(monkeypatch, row=None)
    with pytest.raises(AuthorityRefusal):
        repo.reserve(epoch=1, binding=_legacy_binding(sid, sid), client_request={}, owner=None)
    assert published == []


def test_legacy_adoption_refuses_foreign_legacy_id(monkeypatch):
    sid = 'local-' + 'd' * 64
    repo, published = _legacy_repo(monkeypatch, row=SimpleNamespace(session_id=sid))
    with pytest.raises(AuthorityRefusal):
        repo.reserve(epoch=1, binding=_legacy_binding(sid, 'other'), client_request={}, owner=None)
    assert published == []
