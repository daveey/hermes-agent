"""V2 owns settlement history even after v1 stops publishing. [daveey]"""
from copy import deepcopy

from hermes_session_state_collect import collect
from hermes_session_state_reducer import reduce


def test_closure_read_failure_cannot_certify_completion(db):
    inputs = collect(db, 'chat')
    parts = inputs['parts']
    parts['started'] = True
    parts['turn'] = {'state': 'completed', 'generation': parts['generation']}
    inputs['errors'] = {'dependency:remote/default/parent': 'owner_snapshot_unavailable'}
    state = reduce(inputs, now=1000)
    assert state.header.status == 'unknown'
    assert state.header.stripe == 'none'
    assert state.settlement['coverage']['state'] == 'unknown'
    assert state.sources['dependency:remote/default/parent']['coverage'] == 'unknown'
    inputs['errors'] = {}
    recovered = reduce(inputs, now=1000)
    assert recovered.header.status == 'done'
    assert recovered.settlement['coverage']['state'] == 'complete'


def test_control_ask_is_settled_once_without_legacy_card_classifier(db, monkeypatch):
    import hermes_session_state_unified as unified
    import hermes_state_outcome as outcome
    import pytest

    inputs = collect(db, 'chat')
    inputs['parts']['control_asks'] = [{'id': 'approval-one', 'question': 'Proceed?'}]
    original = unified.settle
    snapshots = []

    def capture(parts, panel, snapshot, coverage, failures):
        snapshots.append(deepcopy(snapshot))
        return original(parts, panel, snapshot, coverage, failures)

    monkeypatch.setattr(unified, 'settle', capture)
    monkeypatch.setattr(outcome, 'card_items_from_rows', lambda *a, **kw: pytest.fail('second classifier'))
    state = reduce(inputs, now=1000)
    assert state.header.status == 'needs_you'
    assert [ask.id for ask in state.asks] == ['approval-one']
    assert snapshots[0]['asks'] == [{'id': 'approval-one', 'question': 'Proceed?'}]


def test_missing_failed_child_is_retained_until_acknowledged(store, db, monkeypatch):
    inputs = collect(db, 'chat')
    parts = inputs['parts']
    parts.update(subagents=[{'id': 'subagent:child', 'state': 'failed'}],
                 processes=[], lost_before=[], acknowledged=set())
    monkeypatch.setattr(store, '_collect', lambda *a, **kw: deepcopy(inputs))
    first = store.recompute('chat')
    assert first['header']['reason_codes'] == ['linked_work_unsuccessful']
    assert first['settlement']['failures'][0]['id'] == 'subagent:child'
    parts['subagents'] = []
    second = store.recompute('chat')
    assert second['settlement']['failures'] == first['settlement']['failures']
    assert second['header']['status'] == 'attention'
    assert store.recompute('chat')['rev'] == second['rev']
    parts['acknowledged'] = {'subagent:child'}
    third = store.recompute('chat')
    assert third['settlement']['failures'] == []
    assert third['header']['status'] == 'idle'
