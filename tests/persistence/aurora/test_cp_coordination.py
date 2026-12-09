"""Whole coordination repository composition, SQL veto and cross-facet lifecycle."""
import inspect

import pytest

from persistence.authority.coordination import CoordinationRepository
from persistence.authority.subagents import SubagentLedger, SubagentState, SubagentWrite
from tests.persistence.aurora.legacy._coordination import AuroraCoordination
from persistence.aurora.coordination_cp.coordination import CPCoordination
from persistence.core.errors import PersistenceError
from tests.persistence.aurora import test_cp_hygiene as hygiene


isolated_cp = hygiene.isolated_cp
owned_graph = hygiene.owned_graph
hygiene_cp = hygiene.cp


@pytest.fixture
def cp(hygiene_cp):
    hygiene_cp.coordination = CPCoordination(hygiene_cp.transaction)
    return hygiene_cp


def public(cls):
    return {name for name, value in inspect.getmembers(cls, inspect.isfunction) if not name.startswith('_')}


def test_every_supported_coordination_and_subagent_public_verb_is_present():
    protocol = public(CoordinationRepository) | public(SubagentLedger)
    assert protocol <= public(CPCoordination)
    assert public(AuroraCoordination)-{'for_worker_graph'} == public(CPCoordination)
    for name in public(CPCoordination):
        assert list(inspect.signature(getattr(CPCoordination, name)).parameters) == list(inspect.signature(getattr(AuroraCoordination, name)).parameters), name


def test_complete_composed_repository_uses_one_transaction_and_no_sql(cp):
    repo = cp.coordination
    assert not hasattr(repo, '_local') and not hasattr(repo, '_store')
    assert repo.increment_hygiene_failure_streak(session_key='route') == 1
    assert repo.try_acquire_compression_lock(session_id='s', holder='live')
    assert repo.get_compression_lock_holder(session_id='s') == 'live'
    repo.release_compression_lock(session_id='s', holder='live')
    assert repo.request_handoff(session_id='s', platform='telegram', require_settled=True)
    assert repo.claim_handoff(session_id='s')
    repo.complete_handoff(session_id='s')
    assert repo.put_subagent(subagent_id='child', expected=None, now=1,
        write=SubagentWrite(state=SubagentState.RESUMABLE, pinned=True, owner_pid=None, owner_started_at=None,
            stop_cause=None, document={'auto_promised': True}, expires_at=None))
    assert repo.has_owed_subagents()
    assert repo.cancel_expired_subagent(subagent_id='child', note='not expired') is False
    assert repo.has_replayable_completions() is False
    assert all(path.startswith('/v1/coordination/profile-graph/') for path, body in cp.requests)
    cp.transaction.close()
    for fn in (lambda: repo.has_owed_subagents(), lambda: repo.has_replayable_completions(),
               lambda: repo.has_pending_handoffs(), lambda: repo.list_obligation_owners()):
        with pytest.raises(PersistenceError):
            fn()


def test_empty_supported_domains_are_real_cp_reads_not_unsupported(cp):
    repo = cp.coordination
    assert repo.list_inflight_subagents() == ()
    assert repo.list_pinned_subagents(max_resumable=5) == ()
    assert repo.list_waiting_subagents() == ()
    assert repo.list_inflight_delegations() == ()
    assert repo.list_pending_handoffs() == ()
    assert repo.list_orphan_completions(now=42) == ()
    assert repo.get_delegation_route(delegation_id='missing') is None
    assert cp.reads == 7