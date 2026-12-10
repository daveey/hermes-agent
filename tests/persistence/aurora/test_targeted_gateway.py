"""Physical gateway commands preserve typed outcomes without any graph fallback."""
from pathlib import Path

import pytest

from persistence.aurora._base import Context
from persistence.aurora.coordination_cp.assembly import PhysicalRepositories
from persistence.aurora.coordination_cp.bindings import CPBindings
from persistence.aurora.coordination_cp.subagents import CPSubagents
from persistence.aurora.coordination_cp.transaction import CoordinationClient, GraphTransaction, Owner
from persistence.core.context import ProfileScope
from persistence.core.errors import AuthorityRefusal, PermanentStoreError, StoreUnavailable
from tests.persistence.aurora.test_narrow_startup import Wire


def invoke(repo, operation):
    if operation == 'release':
        return repo.release_handed_off_receipts(epoch=7, lanes=frozenset({'telegram', 'api'}))
    return repo.mark_subagents_gateway_shutdown(owner_pid=42)


def direct(wire, operation, preserve=True):
    tx = GraphTransaction(CoordinationClient(wire, Owner('a'*32, '/fixture')),
                          read_only=False, preserve_epoch=preserve)
    ctx = Context(wire, ProfileScope(Path('/fixture'), 'default'), read_only=False,
                  coordination_owner=tx.client.owner)
    return (CPBindings(tx, ctx) if operation == 'release' else CPSubagents(tx, ctx)), tx


@pytest.mark.parametrize('operation', ['release', 'shutdown'])
@pytest.mark.parametrize('preserve', [True, False])
def test_physical_commands_send_explicit_epoch_policy_and_exact_owner(operation, preserve):
    response = {'revision': 2, 'handed_off': {'o': ['s', 'api']}} if operation == 'release' else {'revision': 2, 'updated': 3}
    wire = Wire([response])
    repo, _ = direct(wire, operation, preserve)
    assert invoke(repo, operation) == ({'o': ('s', 'api')} if operation == 'release' else 3)
    suffix = 'bindings/release-handed-off' if operation == 'release' else 'subagents/gateway-shutdown'
    fields = {'epoch': 7, 'lanes': ['api', 'telegram']} if operation == 'release' else {'owner_pid': 42}
    assert wire.calls == [('/v1/coordination/' + suffix, {
        **fields, 'install_id': 'a'*32, 'profile_home': '/fixture', 'preserve_epoch': preserve})]


@pytest.mark.parametrize('operation', ['release', 'shutdown'])
def test_primary_assembly_bypasses_domain_and_graph_reads(tmp_path, monkeypatch, operation):
    (tmp_path / 'install_id').write_text('a'*32 + '\n')
    monkeypatch.setattr('persistence.aurora.coordination_cp.assembly.get_default_hermes_root', lambda **kw: tmp_path)
    response = {'revision': 1, 'handed_off': {}} if operation == 'release' else {'revision': 1, 'updated': 0}
    wire = Wire([response])
    scope = ProfileScope(tmp_path, 'default')
    physical = PhysicalRepositories(wire, scope, read_only=False, turn_leases=None)
    repo = physical.repositories['bindings' if operation == 'release' else 'coordination']
    assert invoke(repo, operation) == ({} if operation == 'release' else 0)
    assert len(wire.calls) == 1
    assert wire.calls[0][1]['preserve_epoch'] is True
    assert wire.calls[0][1]['profile_home'] == str(tmp_path)
    assert not any(path.endswith(('/read', '/page', '/replace', '/patch')) for path, _ in wire.calls)
    physical.close()
    with pytest.raises(StoreUnavailable):
        invoke(repo, operation)
    assert len(wire.calls) == 1


@pytest.mark.parametrize('operation', ['release', 'shutdown'])
@pytest.mark.parametrize('state', ['closed', 'read_only'])
def test_handle_refusal_precedes_any_request(operation, state):
    wire = Wire([])
    repo, tx = direct(wire, operation)
    if state == 'closed':
        tx.close()
    else:
        tx.read_only = True
    with pytest.raises(StoreUnavailable if state == 'closed' else PermanentStoreError):
        invoke(repo, operation)
    assert wire.calls == []


@pytest.mark.parametrize('operation', ['release', 'shutdown'])
@pytest.mark.parametrize('error', [StoreUnavailable('unknown publication'), TimeoutError('lost ACK'),
    AuthorityRefusal('stale_epoch', field='runtime_epoch'), AuthorityRefusal('revision_conflict')])
def test_failed_command_is_not_replayed_or_marked_retry_safe(operation, error):
    wire = Wire([error])
    repo, _ = direct(wire, operation)
    with pytest.raises(type(error)) as raised:
        invoke(repo, operation)
    assert raised.value is error
    assert not getattr(error, 'coordination_retry_safe', False)
    assert len(wire.calls) == 1


@pytest.mark.parametrize('revision', [None, True, 0, -1, 2**63, '1', 1.0])
@pytest.mark.parametrize('operation', ['release', 'shutdown'])
def test_invalid_revision_ack_fails_closed(operation, revision):
    response = {'revision': revision, 'handed_off': {}} if operation == 'release' else {'revision': revision, 'updated': 0}
    wire = Wire([response])
    repo, _ = direct(wire, operation)
    with pytest.raises(PermanentStoreError):
        invoke(repo, operation)
    assert len(wire.calls) == 1


@pytest.mark.parametrize('response', [None, [], {}, {'revision': 1, 'updated': 0, 'extra': 1},
    {'revision': 1, 'updated': True}, {'revision': 1, 'updated': -1}, {'revision': 1, 'updated': 2**63},
    {'revision': 1, 'updated': '0'}, {'revision': 1, 'updated': 0.0}])
def test_invalid_shutdown_count_or_envelope_never_becomes_success(response):
    wire = Wire([response])
    repo, _ = direct(wire, 'shutdown')
    with pytest.raises(PermanentStoreError):
        invoke(repo, 'shutdown')
    assert len(wire.calls) == 1


@pytest.mark.parametrize('response', [None, [], {}, {'revision': 1, 'handed_off': {}, 'extra': 1},
    {'revision': 1, 'handed_off': []}, {'revision': 1, 'handed_off': {'o': ['s']}},
    {'revision': 1, 'handed_off': {'o': ['s', 1]}}, {'revision': 1, 'handed_off': {1: ['s', 'api']}}])
def test_invalid_handoff_result_never_becomes_partial_success(response):
    wire = Wire([response])
    repo, _ = direct(wire, 'release')
    with pytest.raises(PermanentStoreError):
        invoke(repo, 'release')
    assert len(wire.calls) == 1


def test_empty_lanes_still_require_strict_release_command():
    wire = Wire([{'revision': 1, 'handed_off': {}}])
    repo, _ = direct(wire, 'release')
    assert repo.release_handed_off_receipts(epoch=7, lanes=frozenset()) == {}
    assert wire.calls[0][1]['lanes'] == []
    assert wire.calls[0][1]['preserve_epoch'] is True
