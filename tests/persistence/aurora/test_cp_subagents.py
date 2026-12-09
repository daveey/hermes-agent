"""Full public resumable facet against actual Aurora closures with SQL veto."""
from __future__ import annotations

import copy
import inspect
import json
import sqlite3
from dataclasses import replace
from types import SimpleNamespace

import pytest

from persistence.authority.subagents import (
    AUTO_RESUME_MAX_ATTEMPTS, AutoRefusal, GaveUpCompletion, GiveUpOutcome, SubagentLimits, SubagentState, SubagentWrite,
)
from tests.persistence.aurora.legacy import _worker_graph as graph
from tests.persistence.aurora.legacy._coordination import AuroraCoordination
from persistence.aurora.coordination_cp import subagent_rows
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


def both(cp, monkeypatch, method, **kwargs):
    before = copy.deepcopy(cp.snapshot)
    with monkeypatch.context() as oracle:
        oracle.setattr(sqlite3, 'connect', _SQLITE_CONNECT)
        if method == 'list_pinned_subagents':
            # Exercise the unchanged physical read-only legacy public method on
            # a disposable file; never a production database or a caller facade.
            with _SQLITE_CONNECT(cp.pinned_path) as conn:
                graph._setup(conn)
                graph._hydrate(conn, cp.snapshot)
            cp.legacy._store = SimpleNamespace(require_open=lambda: None, store_path=cp.pinned_path)
        expected = ledger.result(lambda: getattr(cp.legacy, method)(**kwargs))
    changed = copy.deepcopy(cp.snapshot)
    cp.snapshot = before
    actual = ledger.result(lambda: getattr(cp.subagents, method)(**kwargs))
    assert actual == expected, (method, actual, expected)
    assert cp.snapshot == changed, method
    return actual[1]


def test_complete_run_claim_auto_start_and_checkpoint_lifecycle(cp, monkeypatch):
    assert both(cp, monkeypatch, 'put_subagent', subagent_id='s', write=write(), expected=None, now=10)
    both(cp, monkeypatch, 'get_subagent', subagent_id='s')
    both(cp, monkeypatch, 'list_inflight_subagents')
    both(cp, monkeypatch, 'mark_subagents_gateway_shutdown', owner_pid=100)
    both(cp, monkeypatch, 'checkpoint_subagent', subagent_id='s', cwd='/tmp/example', repo_baselines={'repo': {'sha': 'x'}}, now=12)
    expected = cp.subagents.get_subagent(subagent_id='s')
    resumable = write(state=SubagentState.RESUMABLE, document={'auto_promised': True, 'auto_attempts': 0, 'unit_id': 'd'})
    both(cp, monkeypatch, 'put_subagent', subagent_id='s', write=resumable, expected=expected, now=13)
    both(cp, monkeypatch, 'list_continuable_subagents', unit_id='d')
    both(cp, monkeypatch, 'has_owed_subagents')
    both(cp, monkeypatch, 'list_waiting_subagents', now=14)
    both(cp, monkeypatch, 'list_auto_resume_candidates', owed_only=True)
    claim = both(cp, monkeypatch, 'claim_auto_resume', subagent_id='s', expected_attempts=0, parent_session_id='parent',
        owner_pid=100, owner_started_at=200, now=15)
    both(cp, monkeypatch, 'confirm_auto_start', subagent_id='s')
    both(cp, monkeypatch, 'start_auto_resumed_run', subagent_id='s', write=write(), expected=claim.record, owner_pid=100, now=16)
    both(cp, monkeypatch, 'subagent_parent_superseded', parent_session_id='absent-parent')


@pytest.mark.parametrize('state', list(SubagentState))
@pytest.mark.parametrize('method', ['get_subagent', 'list_inflight_subagents', 'list_continuable_subagents',
    'list_pinned_subagents', 'list_auto_resume_candidates', 'has_owed_subagents', 'list_waiting_subagents',
    'checkpoint_subagent', 'mark_subagents_gateway_shutdown', 'claim_subagent', 'cancel_expired_subagent',
    'cancel_manual_subagent_claim', 'confirm_auto_start'])
def test_all_state_guards_and_reads(cp, monkeypatch, state, method):
    seed(cp, state=state.value)
    kwargs = {}
    if method in ('get_subagent', 'checkpoint_subagent', 'claim_subagent', 'cancel_expired_subagent', 'cancel_manual_subagent_claim', 'confirm_auto_start'):
        kwargs['subagent_id'] = 's'
    if method == 'list_continuable_subagents':
        kwargs['unit_id'] = 'd'
    if method == 'list_pinned_subagents':
        kwargs.update(max_resumable=1, now=42)
    if method == 'checkpoint_subagent':
        kwargs.update(cwd='/tmp/example', repo_baselines={'repo': [1, 2]}, now=42)
    if method == 'mark_subagents_gateway_shutdown':
        kwargs['owner_pid'] = 100
    if method == 'claim_subagent':
        kwargs.update(expected_state=SubagentState.RESUMABLE, owner_pid=100, owner_started_at=None, now=42)
    if method in ('cancel_expired_subagent', 'cancel_manual_subagent_claim'):
        kwargs.update(note='parent decided', now=42)
    if method == 'cancel_manual_subagent_claim':
        kwargs['state'] = SubagentState.STOPPED
    both(cp, monkeypatch, method, **kwargs)


@pytest.mark.parametrize('raw', ['{}', '{"auto_promised":false}', '{"auto_promised":"false"}',
    '{"auto_promised":true,"auto_gave_up":false}', '{"auto_promised":"1tail"}',
    '{"auto_promised":"\\u00a01"}', '{"auto_promised":true,"unit_id":7}',
    '{"auto_promised":true,"unit_id":null,"delegation_id":"d"}'])
def test_owed_sql_coercion_not_python_truth(cp, monkeypatch, raw):
    seed(cp, record_json=raw)
    for method, kwargs in [('has_owed_subagents', {}), ('list_auto_resume_candidates', {'owed_only': True}),
        ('list_continuable_subagents', {'unit_id': 'd'}), ('list_waiting_subagents', {'now': 42})]:
        both(cp, monkeypatch, method, **kwargs)


@pytest.mark.parametrize('state', [None, SubagentState.STOPPED, SubagentState.SUPERSEDED])
@pytest.mark.parametrize('case', ['resumable', 'claimed-auto', 'claimed-manual', 'expired', 'wrong-state'])
def test_note_exact_json_order_and_state_guards(cp, monkeypatch, state, case):
    row = seed(cp)
    if case.startswith('claimed'):
        row['state'] = 'claimed'
        if case == 'claimed-auto':
            row['record_json'] = '{ "other" : "\\u0061", "auto_claim" : "p", "auto_promised" : true }'
    if case in ('expired', 'wrong-state'):
        row['state'] = 'expired' if case == 'expired' else 'running'
    both(cp, monkeypatch, 'note_subagent', subagent_id='s', note='stop é', state=state, unpin=True, unstarted_claim=True, now=42)


@pytest.mark.parametrize('target', [SubagentState.RESUMABLE, SubagentState.RUNNING])
@pytest.mark.parametrize('promised', [None, True, False])
@pytest.mark.parametrize('case', ['normal', 'cancel-stopped', 'cancel-superseded', 'wrong-owner', 'auto'])
def test_manual_handback_parent_last_word_and_unpin(cp, monkeypatch, target, promised, case):
    record = {'auto_promised': True, 'auto_attempts': 1}
    if case.startswith('cancel'):
        record['auto_cancel'] = {'state': 'stopped' if case == 'cancel-stopped' else 'superseded', 'note': 'parent says no'}
    if case == 'auto':
        record['auto_claim'] = 'parent'
    seed(cp, state='claimed', record_json=json.dumps(record))
    both(cp, monkeypatch, 'hand_back_subagent', subagent_id='s', state=target, promised=promised,
        owner_pid=999 if case == 'wrong-owner' else 100)


@pytest.mark.parametrize('kind', list(AutoRefusal))
@pytest.mark.parametrize('case', ['claimed-mine', 'claimed-other', 'stopped', 'missing'])
def test_refusal_settlement_refund_is_same_row_and_exact_text(cp, monkeypatch, kind, case):
    if case != 'missing':
        seed(cp, state='stopped' if case == 'stopped' else 'claimed',
             owner_pid=999 if case == 'claimed-other' else 100,
             record_json='{ "auto_claim": "p", "auto_attempts":2, "untouched":1e2 }')
    both(cp, monkeypatch, 'settle_auto_refusal', subagent_id='s', kind=kind, attempts=1, note='refused', owner_pid=100)


@pytest.mark.parametrize('case', ['good', 'cap', 'moved-attempts', 'not-promised', 'off', 'wrong-state', 'missing'])
def test_auto_claim_and_start_guards(cp, monkeypatch, case):
    raw = {'auto_promised': True, 'auto_attempts': 0}
    if case == 'cap':
        raw['auto_attempts'] = AUTO_RESUME_MAX_ATTEMPTS
    if case == 'not-promised':
        raw['auto_promised'] = False
    if case == 'off':
        raw['auto_off'] = 'no'
    if case != 'missing':
        seed(cp, state='running' if case == 'wrong-state' else 'resumable', record_json=json.dumps(raw))
    both(cp, monkeypatch, 'claim_auto_resume', subagent_id='s', expected_attempts=1 if case == 'moved-attempts' else raw['auto_attempts'],
        parent_session_id='parent', owner_pid=100, owner_started_at=200, now=42)


@pytest.mark.parametrize('attempts', [None, 0, 1, 2, 1.5, '2.5', 'false', '1e0'])
def test_start_cancelled_refunds_numeric_json_parameter_spellings(cp, monkeypatch, attempts):
    raw = {'auto_note': 'cancelled'}
    if attempts is not None:
        raw['auto_attempts'] = attempts
    seed(cp, state='stopped', record_json=json.dumps(raw))
    expected = cp.subagents.get_subagent(subagent_id='s')
    both(cp, monkeypatch, 'start_auto_resumed_run', subagent_id='s', write=write(), expected=expected, owner_pid=100, now=42)


@pytest.mark.parametrize('case', ['owed', 'not-owed', 'expired', 'no-completion', 'no-unit', 'route-moved', 'duplicate-completion'])
def test_give_up_marks_and_completion_are_atomic_and_no_replace(cp, monkeypatch, case):
    seed(cp, state='expired' if case == 'expired' else 'resumable',
        record_json='{"auto_promised":false}' if case == 'not-owed' else '{"auto_promised":true}')
    if case != 'no-unit':
        ledger.seed(cp)
    if case == 'duplicate-completion':
        cp.snapshot['ledger']['delegations'].append(ledger.delegation('report'))
    completion = GaveUpCompletion(unit_id='d', unit_updated_at=4.0 if case == 'route-moved' else 3.0,
        event={'delegation_id': 'report', 'session_key': 'origin', 'goal': 'g'}, result={'error': 'failed'}, owner_pid=100, owner_started_at=200)
    before = copy.deepcopy(cp.snapshot)
    answer = both(cp, monkeypatch, 'give_up_auto_resume', subagent_id='s', reason='exhausted',
        completion=None if case == 'no-completion' else completion, now=42)
    if case == 'route-moved':
        assert answer == GiveUpOutcome.ROUTE_MOVED and cp.snapshot == before


@pytest.mark.parametrize('case', ['manual', 'auto', 'resumable', 'superseded', 'expired', 'not-owed', 'moved'])
def test_dismiss_exact_record_cas_and_cancellation(cp, monkeypatch, case):
    row = seed(cp)
    if case in ('manual', 'auto'):
        row['state'] = 'claimed'
    if case == 'auto':
        row['record_json'] = '{"auto_claim":"p","auto_promised":true}'
    if case in ('superseded', 'expired'):
        row['state'] = case
    if case == 'not-owed':
        row.update(state='expired', record_json='{}')
    expected = subagent_rows.record(row)
    if case == 'moved':
        expected = replace(expected, updated_at=3)
    both(cp, monkeypatch, 'dismiss_subagent', expected=expected, note='dismiss', now=42)


@pytest.mark.parametrize('promised_only', [True, False])
@pytest.mark.parametrize('selector', ['session_key', 'origin_ui_session_id', 'parent_session_id', 'none'])
def test_session_supersession_all_claim_branches_in_one_cut(cp, monkeypatch, promised_only, selector):
    ledger.seed(cp)
    for sid, state, document in [('auto', 'claimed', {'auto_claim': 'p', 'unit_id': 'd'}),
        ('manual', 'claimed', {'unit_id': 'd'}), ('resume', 'resumable', {'unit_id': 'd', 'auto_promised': True}),
        ('expired', 'expired', {'unit_id': 'd', 'auto_promised': True}), ('no-debt', 'resumable', {'unit_id': 'd'}),
        ('other', 'resumable', {'unit_id': 'other'})]:
        seed(cp, sid=sid, state=state, record_json=json.dumps(document))
    kwargs = {} if selector == 'none' else {selector: {'session_key': 'origin', 'origin_ui_session_id': 'ui', 'parent_session_id': 'parent'}[selector]}
    both(cp, monkeypatch, 'supersede_subagents_for_session', note='parent moved', promised_only=promised_only, **kwargs)


@pytest.mark.parametrize('max_pins', [-1, 0, 2, 10])
def test_limits_ttl_debt_retention_and_order(cp, monkeypatch, max_pins):
    for i in range(6):
        seed(cp, sid=str(i), updated_at=float(i), expires_at=42.0 if i in (1, 4) else None,
            state='expired' if i == 0 else 'resumable', record_json='{}' if i == 0 else '{"auto_promised":true}')
    both(cp, monkeypatch, 'apply_subagent_limits', limits=SubagentLimits(ttl_hours=0, max_resumable=max_pins), subagent_id='1', now=1000000)
    both(cp, monkeypatch, 'list_pinned_subagents', max_resumable=max_pins, now=1000000)


def test_stale_put_record_does_not_overwrite(cp, monkeypatch):
    row = seed(cp)
    expected = replace(subagent_rows.record(row), updated_at=999)
    both(cp, monkeypatch, 'put_subagent', subagent_id='s', write=write(), expected=expected, now=42)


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


@pytest.mark.parametrize('cancel', ['ordinary text', '{"state":"stopped","note":"x"}', 1, None])
def test_handback_never_decodes_a_string_cancel_as_object(cp, monkeypatch, cancel):
    seed(cp, state='claimed', record_json=json.dumps({'auto_promised': True, 'auto_cancel': cancel}))
    both(cp, monkeypatch, 'hand_back_subagent', subagent_id='s', state=SubagentState.RESUMABLE, promised=True, owner_pid=100)


@pytest.mark.parametrize('event', [
    {'delegation_id': 'report', 'dispatched_at': '1.5', 'completed_at': '2.5'},
    {'delegation_id': 7, 'session_key': 3, 'origin_ui_session_id': True, 'parent_session_id': 1.5, 'origin_session_id': 2},
])
def test_completion_column_affinity_keeps_event_payload_literal(cp, monkeypatch, event):
    seed(cp)
    ledger.seed(cp)
    completion = GaveUpCompletion(unit_id='d', unit_updated_at=3.0, event=event, result={}, owner_pid=100, owner_started_at=200)
    both(cp, monkeypatch, 'give_up_auto_resume', subagent_id='s', reason='exhausted', completion=completion, now=42)


def test_exact_complete_public_legacy_signatures():
    for name, fn in inspect.getmembers(CPSubagents, inspect.isfunction):
        if name.startswith('_'):
            continue
        assert list(inspect.signature(fn).parameters) == list(inspect.signature(getattr(AuroraCoordination, name)).parameters), name