"""Actual ready/review claim snapshots with synthetic authority certificates. [daveey]

Native issuance is NOT mocked as proof here: the event itself is an explicit
fixture. These tests exercise reducers, closure, claim transactions and gates.
"""
import copy
import json
import os
import time
from types import SimpleNamespace

import pytest

from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_dispatch as dispatch
from hermes_cli import kanban_db_sync as sync
from hermes_cli import kanban_usage_accounting as accounting
from hermes_cli import kanban_usage_certificate as cert
from hermes_cli import kanban_usage_disposition_eval as evaluator
from hermes_cli import kanban_usage_selection as selection
from hermes_cli.kanban_selfwork_local_source import digest
from hermes_cli.kanban_selfwork_exception import TARGET, Refused
from tests.hermes_cli import test_kanban_spend_budget as spending
from tests.hermes_cli import test_kanban_worker_node as helpers

kanban_home = spending.kanban_home
svc = helpers.svc
gws = helpers.gws


def selected_pair():
    kind = 'amendment_native_choice_v1'
    policy, candidate = selection.candidate(kind)
    for task, entries in candidate.items():
        for entry in entries:
            if entry['lower_bound'].get('cache_read_tokens', 0):
                return selection.validate(dict(version=1, authority_kind=kind, request=selection.REQUEST,
                    decision_operation=selection.DECISION, historical_cutoff=policy.cutoff,
                    proposal_sha256=policy.sha256, tasks={task: [entry]}))
    raise AssertionError('fixture requires a nonzero cache-read floor')


def fixture_certificate(selected):
    value = dict(version=1, authority_kind=selected['authority_kind'], request=selection.REQUEST,
        intent_sha256=TARGET.intent_sha256, rejection_sha256=TARGET.rejection_sha256,
        native=dict(operation_id='fixture-native', request_id='fixture-request', revision=1,
                    fingerprint='a'*64, install='fixture-install', profile='default', session='chooser',
                    selection_binding=selection.selected_digest(selected)), source_binding_sha256='b'*64,
        proposal_sha256=selected['proposal_sha256'], selected=selected,
        selected_sha256=selection.selected_digest(selected),
        ratifier=dict(gateway='hub', profile='default', session='coordinator-chat', ownership_link_uid='fixture-link'),
        cutoff=selected['historical_cutoff'], expires_at=selection.EXPIRES)
    value['ratification_id'] = digest(value)
    return value


def fixture_activation(selected, task):
    value = fixture_certificate(selected)
    policy = digest(dict(ratification_id=value['ratification_id'], selected_sha256=value['selected_sha256'],
                         expires_at=selection.EXPIRES))
    return dict(version=1, certificate=value, ratification_event_uid='00000000-0000-4000-8000-000000000001',
        target_task=task, target_subset_sha256=digest(selected['tasks'][task]), policy_id=policy,
        activation_group_id=policy, activated_at=selection.EXPIRES-101, expires_at=selection.EXPIRES)


@pytest.fixture
def prior(gws, monkeypatch):
    hub, worker = gws
    hub.enter()
    selected = selected_pair()
    task = next(iter(selected['tasks']))
    with monkeypatch.context() as patch:
        patch.setattr(sync, 'new_task_id', lambda conn: task)
        assert kb.create_task(hub.conn, title='fixture historical debt', assignee='default', runs_on=['linux']) == task
    # Seed historical rows explicitly; only the *next* claim is the entrypoint
    # under test. Real source release/sync has its own unmodified integration suite.
    lock = 'fixture-prior-claim'
    entry = selected['tasks'][task][0]
    with kb.write_txn(hub.conn):
        cur = hub.conn.execute(
            "INSERT INTO task_runs(uid,task_id,profile,status,started_at,ended_at,outcome) "
            "VALUES(?,?,'default','released',?,?,'released')",
            (entry['run_uid'], task, selected['historical_cutoff']-20, selected['historical_cutoff']-10))
        rid = cur.lastrowid
        kb._append_event(hub.conn, task, 'claimed', dict(claim_lock=lock), run_id=rid)
        kb._append_event(hub.conn, task, 'owner_admitted', dict(session_id='prior-owner'), run_id=rid)
        kb._append_event(hub.conn, task, 'worker_bound', dict(pid=os.getpid(), claim_lock=lock), run_id=rid)
    closure = hub.conn.execute('SELECT task_id,started_at,ended_at,status,outcome FROM task_runs WHERE id=?', (rid,)).fetchone()
    assert closure[3] != 'running', tuple(closure)
    assert accounting.pending(hub.conn, task) == [rid]
    monkeypatch.setattr(evaluator, 'configured_home', lambda: 'hub')
    monkeypatch.setattr(evaluator, 'time', SimpleNamespace(time=lambda: selection.EXPIRES-100))
    return hub, worker, selected, task, rid, lock


def carrier(prior, *, usage=None, final=False, pid=None):
    hub, _, selected, task, rid, lock = prior
    entry = selected['tasks'][task][0]
    usage = dict(entry['lower_bound']) if usage is None else usage
    with kb.write_txn(hub.conn):
        kb._append_event(hub.conn, task, 'worker_result', dict(pid=pid or os.getpid(), claim_lock=lock,
            usage={**dict.fromkeys(('input_tokens','output_tokens','cache_read_tokens','cache_write_tokens'), 0), **usage},
            exit_code=0, usage_final=final, usage_no_turn=False), run_id=rid)


def activate(prior, *, mutate=None):
    hub, _, selected, task, _, _ = prior
    value = fixture_activation(selected, task)
    if mutate:
        mutate(value)
    with kb.write_txn(hub.conn):
        kb._append_event(hub.conn, task, cert.ACTIVATED, value)
    return value


@pytest.mark.parametrize('review', [False, True])
def test_actual_claim_disposes_unknown_without_settling_or_summing(prior, review):
    hub, _, _, task, rid, _ = prior
    carrier(prior)
    activate(prior)
    before = accounting.receipts(hub.conn, task, [rid])
    if review:
        with kb.write_txn(hub.conn):
            hub.conn.execute("UPDATE tasks SET status='review' WHERE id=?", (task,))
    claim = kb.claim_review_task if review else kb.claim_task
    assert claim(hub.conn, task) is not None
    assert accounting.pending(hub.conn, task) == [rid]
    assert accounting.receipts(hub.conn, task, [rid]) == before


@pytest.mark.parametrize('review', [False, True])
def test_settled_run_missing_floor_still_blocks_both_real_claims(prior, review):
    hub, _, _, task, _, _ = prior
    carrier(prior, usage={'cache_read_tokens': 0}, final=True)
    assert accounting.pending(hub.conn, task) == []
    activate(prior)
    if review:
        with kb.write_txn(hub.conn):
            hub.conn.execute("UPDATE tasks SET status='review' WHERE id=?", (task,))
    assert (kb.claim_review_task if review else kb.claim_task)(hub.conn, task) is None
    assert sync.pop_claim_deferral(task) == 'historical_usage_floor_pending'


def test_floor_is_current_snapshot_not_cached(prior):
    hub, _, _, task, rid, _ = prior
    activate(prior)
    assert kb.claim_task(hub.conn, task) is None
    carrier(prior)
    with kb.write_txn(hub.conn):
        result = evaluator.evaluate(hub.conn, task, 'hub')
    assert not result.reason and result.effective_pending == [] and result.raw_pending == [rid]
    with kb.write_txn(hub.conn):
        hub.conn.execute("DELETE FROM task_events WHERE task_id=? AND kind='worker_result'", (task,))
        result = evaluator.evaluate(hub.conn, task, 'hub')
    assert result.reason == 'historical_usage_floor_pending'
    assert result.effective_pending == [rid]


def test_cross_writer_floor_carrier_is_not_authority(prior):
    hub, _, _, task, _, _ = prior
    carrier(prior, pid=os.getpid()+1)
    activate(prior)
    with kb.write_txn(hub.conn):
        result = evaluator.evaluate(hub.conn, task, 'hub')
    assert result.reason == 'historical_receipt_custody_unavailable'
    assert not result.disposed_unknown


def test_no_certificate_and_no_transaction_stay_closed(prior):
    hub, _, _, task, rid, _ = prior
    assert kb.claim_task(hub.conn, task) is None
    with pytest.raises(Refused, match='historical_claim_transaction_required'):
        evaluator.evaluate(hub.conn, task, 'hub')
    with kb.write_txn(hub.conn):
        result = evaluator.evaluate(hub.conn, task, 'hub')
    assert result.effective_pending == [rid]


@pytest.mark.parametrize('mutation', ['digest', 'expiry', 'target', 'native', 'conflict'])
def test_invalid_or_conflicting_certificate_never_disposes(prior, mutation):
    hub, _, _, task, _, _ = prior
    carrier(prior)
    activate(prior)
    def change(value):
        changes = {
            'digest': lambda: value.update(policy_id='c'*64),
            'expiry': lambda: value.update(expires_at=1),
            'target': lambda: value.update(target_task='t_0000000000000000'),
            'native': lambda: value['certificate']['native'].update(selection_binding='d'*64),
            'conflict': lambda: value['certificate']['ratifier'].update(session='other'),
        }
        changes[mutation]()
    activate(prior, mutate=change)
    with kb.write_txn(hub.conn):
        result = evaluator.evaluate(hub.conn, task, 'hub')
    assert result.reason and not result.disposed_unknown
    assert kb.claim_task(hub.conn, task) is None


@pytest.mark.parametrize('review', [False, True])
def test_receipt_disappears_after_preflight_before_claim_transaction(prior, monkeypatch, review):
    hub, _, _, task, rid, _ = prior
    carrier(prior)
    activate(prior)
    if review:
        with kb.write_txn(hub.conn):
            hub.conn.execute("UPDATE tasks SET status='review' WHERE id=?", (task,))
    original_gate = sync.claim_gate
    observed = []
    def race(conn, candidate, *a, **kw):
        assert candidate == task and not conn.in_transaction
        with kb.write_txn(conn):
            conn.execute("DELETE FROM task_events WHERE task_id=? AND kind='worker_result'", (task,))
        observed.append(True)
        return original_gate(conn, candidate, *a, **kw)
    monkeypatch.setattr(sync, 'claim_gate', race)
    assert (kb.claim_review_task if review else kb.claim_task)(hub.conn, task) is None
    assert observed == [True]
    assert sync.pop_claim_deferral(task) == 'historical_usage_floor_pending'
    assert hub.conn.execute('SELECT count(*) FROM task_runs WHERE task_id=?', (task,)).fetchone()[0] == 1
    assert accounting.pending(hub.conn, task) == [rid]


def test_historical_policy_cannot_spare_new_run_or_exhausted_budget(prior, monkeypatch):
    hub, _, _, task, _, _ = prior
    carrier(prior)
    activate(prior)
    from hermes_cli import kanban_spend_budget as budget
    monkeypatch.setattr(budget, 'limits', lambda: budget.Limits(runs=1, cache_read_tokens=0))
    assert kb.claim_task(hub.conn, task) is None
    assert sync.pop_claim_deferral(task) == 'spend_budget_exhausted'
    monkeypatch.setattr(budget, 'limits', lambda: spending.LIMITS)
    new_rid = spending._run(hub.conn, task, outcome='blocked')
    with kb.write_txn(hub.conn):
        kb._append_event(hub.conn, task, 'owner_admitted', dict(session_id='new-unknown'), run_id=new_rid)
    assert kb.claim_task(hub.conn, task) is None
    assert sync.pop_claim_deferral(task) == 'usage_accounting_pending'


def test_duplicate_activation_does_not_add_usage(prior):
    hub, _, _, task, rid, _ = prior
    carrier(prior)
    activate(prior)
    activate(prior)
    from hermes_cli import kanban_spend_budget as budget
    before = budget.spend(hub.conn, task).tokens
    with kb.write_txn(hub.conn):
        result = evaluator.evaluate(hub.conn, task, 'hub')
    assert result.reason is None and result.effective_pending == []
    assert len(result.disposed_unknown) == 1
    assert budget.spend(hub.conn, task).tokens == before
    assert accounting.pending(hub.conn, task) == [rid]


def test_target_only_pickup_and_late_floor_through_real_outbox_feed(prior):
    hub, worker, selected, task, rid, _ = prior
    activate(prior)
    hub.round()
    worker.round()
    worker.enter()
    unrelated = kb.create_task(worker.conn, title='fixture local FK offset', assignee='default')
    spending._run(worker.conn, unrelated, usage={'cache_read_tokens': 0})
    from hermes_cli import kanban_worker_node as node
    node.pickup(worker.conn, budget=1)
    assert kb.get_task(worker.conn, task) is not None
    local_rid = worker.conn.execute('SELECT id FROM task_runs WHERE uid=?',
                                    (selected['tasks'][task][0]['run_uid'],)).fetchone()[0]
    assert local_rid != rid
    assert kb.get_task(worker.conn, TARGET.owner_task) is None
    assert kb.claim_task(worker.conn, task) is None
    assert sync.pop_claim_deferral(task) == 'historical_usage_floor_pending'
    hub.enter()
    carrier(prior)
    hub.round()
    worker.round()
    worker.enter()
    # Original source carrier maps by immutable run UID, not a hub integer.
    # Target-local certificate works without any coordinator row/event.
    observed = accounting.receipts(worker.conn, task, [local_rid])[local_rid]
    assert all(observed[k] >= v for k, v in selected['tasks'][task][0]['lower_bound'].items())
    assert evaluator.present(worker.conn, task), list(worker.conn.execute(
        'SELECT kind,uid FROM task_events WHERE task_id=?', (task,)))
    with kb.write_txn(worker.conn):
        state = evaluator.evaluate(worker.conn, task, 'hub')
    assert state.reason is None and state.effective_pending == [], vars(state)
    claimed = kb.claim_task(worker.conn, task)
    assert claimed is not None, sync.pop_claim_deferral(task)
    assert accounting.pending(worker.conn, task) == [local_rid]
