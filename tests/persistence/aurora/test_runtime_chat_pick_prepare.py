"""Public read-only preparation from the original physical receipt/version cut."""
import copy
from types import SimpleNamespace

import pytest

from persistence.authority.runtime import ChatPickParams, SessionRuntimeState
from persistence.aurora._runtime import AuroraRuntime
from persistence.aurora._base import Context
from persistence.aurora._sessions import AuroraSessions
from persistence.aurora._transport import AuroraTransport
from persistence.core.errors import AuthorityRefusal, PersistenceError
from tests.persistence.aurora import test_runtime_deferred_acceptance as acceptance

owned_graph = acceptance.owned_graph
isolated_cp = acceptance.isolated_cp


@pytest.fixture
def cp(owned_graph, monkeypatch):
    owned_graph.snapshot['authority']['epochs'] = [dict(singleton=1, epoch=1, instance_id='owner')]
    owned_graph.snapshot['observation'] = dict(session_id='sid', state='owned', revision=7, generation=3)
    ctx = Context(owned_graph.remote.transport, acceptance.ProfileScope(profile_dir=acceptance.Path('/fixture'), name='renamed'),
                  False, coordination_owner=acceptance.Owner('a'*32, '/fixture'))
    owned_graph.runtime = AuroraRuntime(ctx)
    owned_graph.ctx = ctx
    # Real pre-port public code gets the same target facts, not a routing/setup failure.
    monkeypatch.setattr(AuroraRuntime, '_check_epoch', lambda self, epoch: None)
    monkeypatch.setattr(AuroraSessions, 'get', lambda self, sid: SimpleNamespace(runtime_revision=7, runtime_generation=3))
    return owned_graph


def prepare(cp, *, epoch=1, digest='digest', params=None):
    return cp.runtime.prepare_chat_pick(epoch, key='request-key', digest=digest, session_id='sid',
                                       params=params or ChatPickParams('request', 'model', {'model': 'new'}, 7, 3))


def stored(cp, value):
    cp.snapshot['authority']['receipts'].append(dict(key='request-key', value=value))


def test_prepare_uses_one_original_cut_and_never_publishes(cp):
    before = copy.deepcopy(cp.snapshot)
    assert prepare(cp) == SessionRuntimeState(revision=7, generation=3)
    assert cp.snapshot == before and cp.reads == 1 and cp.replaces == 0
    assert [path for path, _ in cp.requests] == ['/v1/coordination/worker-graph/pick-observation/read']


@pytest.mark.parametrize('state', ['owned', 'missing', 'foreign'])
@pytest.mark.parametrize('result', [{'revision': 8, 'nullable': None}, {}, {'raw': 'literal\x00TEXT'}])
def test_exact_retry_replays_raw_original_receipt_before_target_fences(cp, state, result):
    import json
    stored(cp, json.dumps({'digest': 'digest', 'result': result}))
    cp.snapshot['observation'].update(state=state, revision=10 if state == 'owned' else None,
                                    generation=9 if state == 'owned' else None)
    before = copy.deepcopy(cp.snapshot)
    assert prepare(cp) == result
    assert cp.snapshot == before and cp.reads == 1 and cp.replaces == 0


@pytest.mark.parametrize('state,reason', [('missing', 'not_found'), ('foreign', 'owner_mismatch')])
def test_new_request_requires_owned_target(cp, state, reason):
    cp.snapshot['observation'].update(state=state, revision=None, generation=None)
    refusal = None
    try:
        prepare(cp)
    except AuthorityRefusal as exc:
        refusal = exc
    assert refusal is not None and refusal.reason == reason
    assert cp.replaces == 0


@pytest.mark.parametrize('revision,generation,reason', [(8, 3, 'revision_conflict'), (7, 4, 'stale_generation')])
def test_preparation_checks_original_target_versions(cp, revision, generation, reason):
    cp.snapshot['observation'].update(revision=revision, generation=generation)
    refusal = None
    try:
        prepare(cp)
    except AuthorityRefusal as exc:
        refusal = exc
    assert refusal is not None and refusal.reason == reason
    assert cp.replaces == 0


@pytest.mark.parametrize('epoch,digest,reason', [(2, 'digest', 'stale_epoch'), (1, 'changed', 'admission_conflict')])
def test_epoch_then_digest_precede_receipt_replay(cp, epoch, digest, reason):
    stored(cp, '{"digest":"digest","result":{"receipt":true}}')
    refusal = None
    try:
        prepare(cp, epoch=epoch, digest=digest)
    except AuthorityRefusal as exc:
        refusal = exc
    assert refusal is not None and refusal.reason == reason
    assert cp.replaces == 0


@pytest.mark.parametrize('status', [409, 503])
def test_readiness_or_dead_cp_is_not_empty_or_local(cp, status):
    cp.read_reply = status, {'detail': {'reason': 'storage_unavailable'}}
    refusal = None
    try:
        prepare(cp)
    except PersistenceError as exc:
        refusal = exc
    assert refusal is not None and cp.reads == 1 and cp.replaces == 0


def test_readonly_prepares_without_allocating_epoch_and_closed_or_dead_refuse(cp):
    cp.runtime = AuroraRuntime(Context(cp.ctx.transport, cp.ctx.scope, True, coordination_owner=cp.ctx.coordination_owner))
    assert prepare(cp) == SessionRuntimeState(revision=7, generation=3)
    assert cp.reads == 1 and cp.replaces == 0
    transport = AuroraTransport(base_url='http://127.0.0.1:4')
    try:
        cp.runtime = AuroraRuntime(Context(transport, cp.ctx.scope, True, coordination_owner=cp.ctx.coordination_owner))
        with pytest.raises(PersistenceError):
            prepare(cp)
    finally:
        transport.close()
    with pytest.raises(PersistenceError):
        prepare(cp)
