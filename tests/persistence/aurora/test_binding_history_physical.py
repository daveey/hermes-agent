"""The real public binding predicate must observe remote history, never SQLite."""
import copy
import sqlite3
from pathlib import Path

import pytest

from hermes_cli.control_plane import ControlPlaneError
from persistence import ProfileScope
from persistence.aurora._base import Context
from persistence.aurora._transport import AuroraTransport
from persistence.aurora.coordination_cp.bindings import CPBindings
from persistence.aurora.coordination_cp.transaction import CoordinationClient, GraphTransaction, Owner
from persistence.core.errors import PermanentStoreError, PersistenceError
from tests.persistence.aurora import test_cp_bindings as contracts
from tests.persistence.aurora.test_binding_sessions_physical import Wire

cp = contracts.cp
owned_graph = contracts.owned_graph


@pytest.fixture(autouse=True)
def no_sqlite(monkeypatch):
    def veto(*args, **kwargs):
        raise AssertionError('No sqlite3.connect, including :memory:')
    monkeypatch.setattr(sqlite3, 'connect', veto)


def repository(cp, replies, *, readonly=False):
    wire = Wire(replies)
    owner = cp.transaction.client.owner
    ctx = Context(AuroraTransport(wire), ProfileScope(profile_dir=Path(owner.profile_home), name='renamed-label'),
                  readonly, coordination_owner=owner)
    return CPBindings(cp.transaction, ctx), wire


@pytest.mark.parametrize('value', [True, False])
def test_public_history_reads_complete_cp_predicate_without_graph_write(cp, value):
    repo, wire = repository(cp, [{'has_history': value}])
    before = copy.deepcopy(cp.snapshot)
    assert repo.target_has_history('session') is value
    assert wire.calls == [('POST', '/v1/coordination/runtime/sessions/history', {
        'body': {**cp.transaction.client.owner.wire(), 'session_id': 'session'}, 'query': {},
    })]
    assert cp.snapshot == before and cp.replaces == 0


@pytest.mark.parametrize('reply', [None, {}, {'has_history': 0}, {'has_history': 1}, {'has_history': None},
                                  {'has_history': []}, {'has_history': False, 'other': 1}])
def test_bad_history_response_never_becomes_false_or_local_fallback(cp, reply):
    repo, wire = repository(cp, [reply])
    with pytest.raises(PermanentStoreError):
        repo.target_has_history('session')
    assert len(wire.calls) == 1 and cp.replaces == 0


@pytest.mark.parametrize('status,reason', [(409, 'storage_unavailable'), (409, 'owner_mismatch'),
                                         (409, 'revision_conflict'), (503, None), (None, None)])
def test_cp_refusal_or_unknown_read_outcome_never_retries_or_falls_back(cp, status, reason):
    error = ControlPlaneError('refused', status=status, detail={'detail': {'reason': reason}} if reason else None)
    repo, wire = repository(cp, [error, error])
    with pytest.raises(PersistenceError):
        repo.target_has_history('session')
    assert len(wire.calls) == 1 and cp.replaces == 0


def test_readonly_may_read_and_closed_handle_may_not(cp):
    repo, wire = repository(cp, [{'has_history': True}], readonly=True)
    assert repo.target_has_history('session') is True
    cp.transaction.close()
    with pytest.raises(PersistenceError, match='closed'):
        repo.target_has_history('session')
    assert len(wire.calls) == 1


def test_real_dead_cp_leaves_no_local_path(cp, tmp_path, monkeypatch):
    monkeypatch.setenv('HERMES_AURORA_CP_TOKEN', 'isolated-dead-cp-token')
    transport = AuroraTransport(base_url='http://127.0.0.1:4', timeout=0.1)
    owner = Owner('a'*32, str(tmp_path.resolve()))
    ctx = Context(transport, ProfileScope(profile_dir=tmp_path, name='label'), False, coordination_owner=owner)
    transaction = GraphTransaction(CoordinationClient(transport, owner), read_only=False)
    repo = CPBindings(transaction, ctx)
    before = set(tmp_path.rglob('*'))
    try:
        with pytest.raises(PersistenceError):
            repo.target_has_history('session')
        assert set(tmp_path.rglob('*')) == before
        assert cp.replaces == 0
    finally:
        transport.close()
