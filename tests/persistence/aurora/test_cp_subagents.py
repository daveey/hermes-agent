"""Full public resumable facet against actual Aurora closures with SQL veto."""
from __future__ import annotations

import sqlite3

import pytest

from persistence.authority.subagents import (
    GaveUpCompletion, SubagentState, SubagentWrite,
)
from persistence.aurora.coordination_cp.subagents import CPSubagents
from persistence.core.errors import PersistenceError
from tests.persistence.aurora import test_cp_delegations as ledger
from tests.persistence.aurora import test_cp_profile_identity as profile

_SQLITE_CONNECT = sqlite3.connect
owned_graph = ledger.owned_graph
isolated_cp = ledger.isolated_cp
ledger_cp = ledger.cp


@pytest.fixture
def cp(ledger_cp, tmp_path):
    ledger_cp.subagents = CPSubagents(ledger_cp.transaction)
    ledger_cp.pinned_path = tmp_path/'pinned-oracle.db'
    return ledger_cp


def seed(cp, sid='s', **values):
    row = profile.row('resumable_subagents', subagent_id=sid, state='resumable', pinned=1, owner_pid=100,
        owner_started_at=200, record_json='{"auto_promised":true,"unit_id":"d"}', created_at=1.0, updated_at=2.0)
    row.update(values)
    cp.snapshot['ledger']['subagents'].append(row)
    return row


def write(**values):
    kwargs = dict(state=SubagentState.RUNNING, pinned=True, owner_pid=100, owner_started_at=200, stop_cause=None,
        document={'goal': 'é', 'auto_claim': 'drop', 'auto_cancel': {'state': 'drop'}, 'state': 'drop'}, expires_at=None)
    kwargs.update(values)
    return SubagentWrite(**kwargs)






























@pytest.mark.parametrize('reply', [(0, {}), (200, b'{bad'), (503, {'detail': 'unavailable'})])
def test_unknown_giveup_write_keeps_one_completion_and_no_replay(cp, reply):
    seed(cp)
    ledger.seed(cp)
    cp.replace_reply = reply
    completion = GaveUpCompletion(unit_id='d', unit_updated_at=3.0, event={'delegation_id': 'report'}, result={}, owner_pid=100, owner_started_at=None)
    with pytest.raises(PersistenceError):
        cp.subagents.give_up_auto_resume(subagent_id='s', reason='cap', completion=completion, now=42)
    assert cp.reads == cp.replaces == 1
    assert [r['delegation_id'] for r in cp.snapshot['ledger']['delegations']] == ['d', 'report']





