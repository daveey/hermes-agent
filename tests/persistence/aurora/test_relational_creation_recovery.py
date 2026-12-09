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
