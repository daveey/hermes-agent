"""Real claim floor/budget transitions; certificates are explicit fixtures. [daveey]

A bounded synthetic candidate supplies round-number floors, never live authority.
The reducers, both claim transactions, budgets and outbox/feed are production.
"""
import copy
import os

import pytest

from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_sync as sync
from hermes_cli import kanban_spend_budget as budget
from hermes_cli import kanban_usage_accounting as accounting
from hermes_cli import kanban_usage_selection as selection
from tests.hermes_cli import test_kanban_usage_disposition_claim as claims

kanban_home = claims.kanban_home
svc = claims.svc
gws = claims.gws
prior = claims.prior


@pytest.fixture
def floor_prior(request, monkeypatch):
    floor = request.param if hasattr(request, 'param') else {'cache_read_tokens': 1000}
    original = claims.selected_pair()
    task = next(iter(original['tasks']))
    value = copy.deepcopy(original)
    value['tasks'][task][0]['lower_bound'] = dict(floor)
    policy, _ = selection.candidate(value['authority_kind'])
    real = selection.candidate
    # Selection data is test-owned. No issuer/native authority is claimed here.
    monkeypatch.setattr(selection, 'candidate', lambda kind: (policy, value['tasks'])
                        if kind == value['authority_kind'] else real(kind))
    monkeypatch.setattr(claims, 'selected_pair', lambda: selection.validate(value))
    return request.getfixturevalue('prior')


def set_lane(prior, review):
    hub, _, _, task, _, _ = prior
    if review:
        with kb.write_txn(hub.conn):
            hub.conn.execute("UPDATE tasks SET status='review' WHERE id=?", (task,))
    return kb.claim_review_task if review else kb.claim_task


def observed(prior, usage):
    hub, _, _, task, rid, lock = prior
    with kb.write_txn(hub.conn):
        kb._append_event(hub.conn, task, 'worker_result', dict(pid=os.getpid(), claim_lock=lock,
            usage=dict(usage), exit_code=75, usage_final=False, usage_no_turn=False), run_id=rid)


def refused(prior, claim, reason):
    hub, _, _, task, rid, _ = prior
    assert claim(hub.conn, task) is None
    assert sync.pop_claim_deferral(task) == reason
    assert accounting.pending(hub.conn, task) == [rid]


@pytest.mark.parametrize('review', [False, True])
def test_certificate_first_floor_then_budget_late_max_and_healthy_progress(floor_prior, monkeypatch, review):
    hub, _, _, task, rid, _ = floor_prior
    claim = set_lane(floor_prior, review)
    claims.activate(floor_prior)
    monkeypatch.setattr(budget, 'limits', lambda: budget.Limits(0, 500))
    refused(floor_prior, claim, 'historical_usage_floor_pending')
    for amount, expected in ((1000, 1000), (1000, 1000), (700, 1000), (1500, 1500), (1500, 1500)):
        observed(floor_prior, {'cache_read_tokens': amount})
        assert budget.spend(hub.conn, task).tokens['cache_read_tokens'] == expected
        refused(floor_prior, claim, 'spend_budget_exhausted')
    monkeypatch.setattr(budget, 'limits', lambda: budget.Limits(0, 2000))
    assert claim(hub.conn, task) is not None
    assert budget.spend(hub.conn, task).tokens['cache_read_tokens'] == 1500
    assert accounting.pending(hub.conn, task) == [rid]


@pytest.mark.parametrize('floor_prior', [dict(input_tokens=0, output_tokens=0,
    cache_read_tokens=0, cache_write_tokens=0)], indirect=True)
@pytest.mark.parametrize('review', [False, True])
def test_certified_zero_requires_each_present_field_not_default_zero(floor_prior, review):
    hub, _, _, task, rid, _ = floor_prior
    claim = set_lane(floor_prior, review)
    claims.activate(floor_prior)
    for field in ('input_tokens', 'output_tokens', 'cache_read_tokens'):
        observed(floor_prior, {field: 0})
        refused(floor_prior, claim, 'historical_usage_floor_pending')
    observed(floor_prior, {'cache_write_tokens': 0})
    assert claim(hub.conn, task) is not None
    assert accounting.pending(hub.conn, task) == [rid]
    assert accounting.receipts(hub.conn, task, [rid])[rid] == dict(input_tokens=0,
        output_tokens=0, cache_read_tokens=0, cache_write_tokens=0)


@pytest.mark.parametrize('floor_prior', [{}, {'cache_read_tokens': 1000, 'cost_usd': 0.25}], indirect=True)
@pytest.mark.parametrize('review', [False, True])
def test_empty_floor_and_mixed_cost_floor_preserve_evidence(floor_prior, review):
    hub, _, selected, task, rid, _ = floor_prior
    floor = selected['tasks'][task][0]['lower_bound']
    claim = set_lane(floor_prior, review)
    claims.activate(floor_prior)
    if floor:
        observed(floor_prior, {'cache_read_tokens': 1000, 'cost_usd': 0.2})
        refused(floor_prior, claim, 'historical_usage_floor_pending')
        observed(floor_prior, {'cost_usd': 0.25})
    before = accounting.receipts(hub.conn, task, [rid])
    assert claim(hub.conn, task) is not None
    assert accounting.pending(hub.conn, task) == [rid]
    assert accounting.receipts(hub.conn, task, [rid]) == before
    assert budget.spend(hub.conn, task).cost_usd == (0.25 if floor else 0)


@pytest.mark.parametrize('review', [False, True])
def test_legitimate_window_boundary_does_not_spare_missing_floor_or_pull_old_usage_in(floor_prior, monkeypatch, review):
    hub, _, selected, task, rid, _ = floor_prior
    cutoff = selected['historical_cutoff']
    with kb.write_txn(hub.conn):
        hub.conn.execute("INSERT INTO task_runs(task_id,profile,status,started_at,ended_at,outcome) "
            "VALUES(?,'default','completed',?,?,'completed')", (task, cutoff, cutoff+1))
    assert budget.spend(hub.conn, task).runs == 0
    claim = set_lane(floor_prior, review)
    claims.activate(floor_prior)
    monkeypatch.setattr(budget, 'limits', lambda: budget.Limits(0, 500))
    refused(floor_prior, claim, 'historical_usage_floor_pending')
    observed(floor_prior, {'cache_read_tokens': 1000})
    assert budget.spend(hub.conn, task).tokens['cache_read_tokens'] == 0
    assert claim(hub.conn, task) is not None
    assert accounting.pending(hub.conn, task) == [rid]
