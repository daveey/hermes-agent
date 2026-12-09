"""Physical epoch allocation: strict acknowledgements and no uncertain replay."""
import copy
import sqlite3

import pytest

from hermes_cli.control_plane import ControlPlaneError
from persistence import ProfileScope
from persistence.aurora._base import Context
from persistence.aurora._runtime import AuroraRuntime
from persistence.aurora._transport import AuroraTransport
from persistence.aurora.coordination_cp.transaction import Owner
from persistence.core.errors import PermanentStoreError, PersistenceError


class Wire:
    def __init__(self, replies):
        self.replies = list(replies)
        self.calls = []

    def request(self, method, path, **kwargs):
        self.calls.append((method, path, kwargs))
        value = self.replies.pop(0)
        if isinstance(value, Exception):
            raise value
        if path.endswith('/conditional/read'):
            return dict(not_modified=False, token=str(len(self.calls)), value=copy.deepcopy(value))
        return copy.deepcopy(value)


@pytest.fixture(autouse=True)
def no_sqlite(monkeypatch):
    def veto(*args, **kwargs):
        raise AssertionError('No SQLite, including memory')
    monkeypatch.setattr(sqlite3, 'connect', veto)


def runtime(tmp_path, replies, readonly=False):
    wire = Wire(replies)
    owner = Owner('a'*32, str(tmp_path))
    ctx = Context(AuroraTransport(wire), ProfileScope(profile_dir=tmp_path, name='default'), readonly,
                  coordination_owner=owner)
    return AuroraRuntime(ctx), wire


def latest(epoch=1, revision=4):
    return {'epoch': epoch, 'revision': revision, 'instance_id': 'old' if epoch is not None else None}


@pytest.mark.parametrize('ack', [None, {}, {'epoch': 2},
    {'epoch': True, 'revision': 5, 'instance_id': 'new'},
    {'epoch': 2, 'revision': 5, 'instance_id': 'foreign'},
    {'epoch': 2, 'revision': True, 'instance_id': 'new'},
    {'epoch': 3, 'revision': 5, 'instance_id': 'new'}])
def test_unknown_ack_is_not_reallocated(tmp_path, ack):
    before = set(tmp_path.rglob('*'))
    repo, wire = runtime(tmp_path, [latest(), ack])
    with pytest.raises(PermanentStoreError):
        repo.begin_epoch(instance_id='new')
    assert len(wire.calls) == 2 and wire.calls[1][1].endswith('/epochs')
    assert set(tmp_path.rglob('*')) == before


def test_positive_uses_original_revision_and_physical_scope(tmp_path):
    repo, wire = runtime(tmp_path, [latest(), {'epoch': 2, 'revision': 5, 'instance_id': 'new'}])
    assert repo.begin_epoch(instance_id='new') == 2
    assert wire.calls[1][2]['body'] == {'install_id': 'a'*32, 'profile_home': str(tmp_path),
                                     'expected_revision': 4, 'instance_id': 'new'}
    assert all('/v1/runtime/epochs' not in call[1] for call in wire.calls)


@pytest.mark.parametrize('error', [
    ControlPlaneError('lost ACK', status=None),
    ControlPlaneError('not known committed', status=503),
    ControlPlaneError('refused', status=409, detail={'detail': {'reason': 'stale_epoch'}}),
])
def test_unknown_http_or_other_refusal_does_not_replay(tmp_path, error):
    repo, wire = runtime(tmp_path, [latest(), error])
    with pytest.raises(PersistenceError):
        repo.begin_epoch(instance_id='new')
    assert len(wire.calls) == 2


def test_only_proven_revision_conflict_recomputes(tmp_path):
    conflict = ControlPlaneError('conflict', status=409, detail={'detail': {'reason': 'revision_conflict'}})
    repo, wire = runtime(tmp_path, [latest(), conflict, latest(2, 5), {'epoch': 3, 'revision': 6, 'instance_id': 'new'}])
    assert repo.begin_epoch(instance_id='new') == 3
    assert len(wire.calls) == 4


def test_readonly_never_allocates(tmp_path):
    repo, wire = runtime(tmp_path, [], readonly=True)
    with pytest.raises(PermanentStoreError, match='read-only'):
        repo.begin_epoch(instance_id='new')
    assert wire.calls == []


def test_owner_scope_mismatch_refuses_before_io(tmp_path):
    wire = Wire([])
    with pytest.raises(PermanentStoreError, match='bound profile home'):
        Context(AuroraTransport(wire), ProfileScope(profile_dir=tmp_path, name='default'), False,
                coordination_owner=Owner('a'*32, str(tmp_path/'foreign')))
    assert wire.calls == []


@pytest.mark.parametrize('value', [{}, {'revision': 0}, {'epoch': True, 'revision': 0, 'instance_id': 'x'},
                                  {'epoch': 1, 'revision': -1, 'instance_id': 'x'}])
def test_malformed_read_never_selects_label_or_mints(tmp_path, value):
    repo, wire = runtime(tmp_path, [value])
    with pytest.raises(PermanentStoreError):
        repo.current_epoch()
    assert len(wire.calls) == 1
