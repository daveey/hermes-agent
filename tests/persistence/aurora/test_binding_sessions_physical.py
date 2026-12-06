"""Real public reserve adapter: owner-aware observation, epoch materialization, no SQLite."""
import copy
import sqlite3
from pathlib import Path

import pytest

from hermes_cli.control_plane import ControlPlaneError
from persistence import ProfileScope
from persistence.aurora._base import Context
from persistence.aurora._binding_sessions import BindingSessions
from persistence.aurora._transport import AuroraTransport
from persistence.aurora.coordination_cp.bindings import CPBindings
from persistence.aurora.coordination_cp.transaction import Owner
from persistence.core.errors import AuthorityRefusal, PermanentStoreError, PersistenceError
from tests.persistence.aurora import test_cp_bindings as contracts

cp = contracts.cp
owned_graph = contracts.owned_graph


class Wire:
    def __init__(self, replies):
        self.replies = list(replies)
        self.calls = []

    def request(self, method, path, **kw):
        self.calls.append((method, path, kw))
        assert self.replies, f'Unexpected HTTP request: {method} {path}'
        reply = self.replies.pop(0)
        if isinstance(reply, Exception):
            raise reply
        return copy.deepcopy(reply)


@pytest.fixture(autouse=True)
def no_sqlite(monkeypatch):
    def veto(*args, **kwargs):
        raise AssertionError('No sqlite3.connect, not even :memory:')
    monkeypatch.setattr(sqlite3, 'connect', veto)


def adapter(tmp_path, replies, readonly=False):
    wire = Wire(replies)
    ctx = Context(AuroraTransport(wire), ProfileScope(profile_dir=tmp_path, name='profile-label'), readonly,
                  coordination_owner=Owner('a'*32, str(tmp_path)))
    obj = BindingSessions()
    obj._ctx = ctx
    return obj, wire


def test_physical_read_uses_exact_owner_not_profile_label(tmp_path):
    obj, wire = adapter(tmp_path, [{'session': {'id': 's', 'profile_name': 'renamed-label'}}])
    assert obj._check_aurora_session_ownership('s') is True
    assert wire.calls == [('POST', '/v1/coordination/runtime/sessions/read', {
        'body': {'install_id': 'a'*32, 'profile_home': str(tmp_path), 'session_id': 's'}, 'query': {},
    })]


@pytest.mark.parametrize('reply', [None, {}, {'session': {}}, {'session': {'id': 'wrong'}},
    {'session': {'id': 's'}}, {'session': [], 'extra': 1}])
def test_malformed_physical_read_is_not_absence_or_adoption(tmp_path, reply):
    obj, wire = adapter(tmp_path, [reply])
    with pytest.raises(PermanentStoreError):
        obj._check_aurora_session_ownership('s')
    assert len(wire.calls) == 1


def test_explicit_missing_read_is_false(tmp_path):
    obj, wire = adapter(tmp_path, [{'session': None}])
    assert obj._check_aurora_session_ownership('s') is False
    assert len(wire.calls) == 1


def test_new_materialization_carries_original_physical_epoch(tmp_path):
    obj, wire = adapter(tmp_path, [{'session': None}, {'session': {'id': 's'}}])
    binding = contracts.spec('s')
    receipt = {'policy': binding.policy, 'principal_id': 'u', 'route': 'route'}
    assert obj._ensure_aurora_session(session_id='s', receipt=receipt, entry=binding.entry, epoch=7)
    method, path, kwargs = wire.calls[-1]
    assert (method, path) == ('PUT', '/v1/sessions/s')
    assert kwargs['body']['physical_owner'] == {'install_id': 'a'*32, 'profile_home': str(tmp_path), 'epoch': 7}
    assert kwargs['body']['profile_name'] == 'profile-label'


def test_physical_materialization_without_epoch_refuses_before_any_write(tmp_path):
    obj, wire = adapter(tmp_path, [{'session': None}])
    binding = contracts.spec('s')
    with pytest.raises(AuthorityRefusal, match='invalid_params'):
        obj._ensure_aurora_session(session_id='s', receipt={'policy': binding.policy}, entry=binding.entry)
    assert not any(c[0] == 'PUT' for c in wire.calls)


@pytest.mark.parametrize('status,reason', [(409, 'storage_unavailable'), (409, 'owner_mismatch'), (503, None), (None, None)])
def test_dead_or_refused_cp_never_materializes_or_falls_back(tmp_path, status, reason):
    error = ControlPlaneError('refused', status=status, detail={'detail': {'reason': reason}} if reason else None)
    obj, wire = adapter(tmp_path, [error])
    with pytest.raises(PersistenceError):
        obj._check_aurora_session_ownership('s')
    assert len(wire.calls) == 1
    assert not list(tmp_path.rglob('*.db'))


def test_public_reserve_passes_epoch_and_preserves_single_graph_commit(cp, tmp_path):
    wire = Wire([{'session': None}, {'session': None}, {'session': {'id': 's'}}])
    owner = Owner('a'*32, '/fixture')
    ctx = Context(AuroraTransport(wire), ProfileScope(profile_dir=Path('/fixture'), name='label'), False,
                  coordination_owner=owner)
    repo = CPBindings(cp.transaction, ctx)
    result = repo.reserve(epoch=1, binding=contracts.spec('s'), owner=None)
    assert result.created and result.binding.session_id == 's'
    assert wire.calls[-1][2]['body'].get('physical_owner') == {**owner.wire(), 'epoch': 1}
    assert cp.replaces == 1


def test_foreign_public_reserve_refuses_before_graph_write(cp):
    before = copy.deepcopy(cp.snapshot)
    wire = Wire([ControlPlaneError('foreign', status=409, detail={'detail': {'reason': 'owner_mismatch'}})])
    ctx = Context(AuroraTransport(wire), ProfileScope(profile_dir=Path('/fixture'), name='label'), False,
                  coordination_owner=Owner('a'*32, '/fixture'))
    with pytest.raises(AuthorityRefusal):
        CPBindings(cp.transaction, ctx).reserve(epoch=1, binding=contracts.spec('s'), owner=None)
    assert cp.snapshot == before and not cp.replaces


def test_readonly_never_observes_or_writes(tmp_path):
    obj, wire = adapter(tmp_path, [], readonly=True)
    with pytest.raises(PermanentStoreError, match='read-only'):
        obj._check_aurora_session_ownership('s')
    assert wire.calls == []

@pytest.mark.parametrize('epoch', [None, True, 0, -1, 2**63, '1'])
def test_invalid_physical_epoch_never_observes_or_writes(tmp_path, epoch):
    obj, wire = adapter(tmp_path, [])
    binding = contracts.spec('s')
    with pytest.raises(AuthorityRefusal):
        obj._ensure_aurora_session(session_id='s', receipt={'policy': binding.policy}, entry=binding.entry, epoch=epoch)
    assert wire.calls == []


@pytest.mark.parametrize('ack', [None, {}, {'session': None}, {'session': {'id': 'other'}}])
def test_unknown_materialization_ack_does_not_replay(tmp_path, ack):
    obj, wire = adapter(tmp_path, [{'session': None}, ack])
    binding = contracts.spec('s')
    with pytest.raises(PermanentStoreError):
        obj._ensure_aurora_session(session_id='s', receipt={'policy': binding.policy}, entry=binding.entry, epoch=1)
    assert [c[0] for c in wire.calls] == ['POST', 'PUT']


def test_graph_session_owner_mismatch_refuses_constructor(cp):
    wire = Wire([])
    ctx = Context(AuroraTransport(wire), ProfileScope(profile_dir=Path('/fixture'), name='label'), False,
                  coordination_owner=Owner('b'*32, '/fixture'))
    with pytest.raises(PermanentStoreError, match='different physical owners'):
        CPBindings(cp.transaction, ctx)
    assert not wire.calls and not cp.replaces

def test_actual_dead_cp_raises_without_any_sqlite_or_local_files(tmp_path, monkeypatch):
    # Explicit fixture authentication avoids unrelated cold config-home setup.
    # The transport/client and refused TCP connection remain real.
    monkeypatch.setenv('HERMES_AURORA_CP_TOKEN', 'isolated-dead-cp-token')
    transport = AuroraTransport(base_url='http://127.0.0.1:4', timeout=0.1)
    ctx = Context(transport, ProfileScope(profile_dir=tmp_path, name='label'), False,
                  coordination_owner=Owner('a'*32, str(tmp_path)))
    obj = BindingSessions()
    obj._ctx = ctx
    before = set(tmp_path.rglob('*'))
    try:
        with pytest.raises(PersistenceError):
            obj._check_aurora_session_ownership('s')
        assert set(tmp_path.rglob('*')) == before
    finally:
        transport.close()
