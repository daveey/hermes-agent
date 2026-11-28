"""Semantic timers must publish without another board/request write. [daveey]"""
from copy import deepcopy
from datetime import datetime, UTC
import math

import pytest

from hermes_cli import kanban_db as kb
from hermes_session_state_collect import collect


@pytest.mark.parametrize('linked', [True, False])
def test_real_clock_wait_runs_past_due_and_warning(store, board, clock, linked):
    task = kb.create_task(board, title='Release window', assignee='worker', session_id='chat' if linked else None)
    if not linked:
        kb.create_task(board, title='Ship after window', assignee='worker', parents=[task], session_id='chat')
    due = math.ceil((clock.now + 3600) / 60) * 60
    stamp = datetime.fromtimestamp(due, UTC).isoformat()
    assert kb.schedule_task(board, task, reason=f'SCHEDULED_UNTIL={stamp} Release window',
                            clock_only=True, awaiting={'kind': 'clock', 'why': 'Release window'})
    from hermes_session_state_deadlines import panel_deadlines
    from hermes_session_state_panel import reduce_panel
    from hermes_session_state_panel_inputs import panel_bundle

    inputs = collect(store.db, 'chat')
    bundle = panel_bundle(inputs, now=clock.now, resolutions=[])
    panel = reduce_panel(bundle, now=clock.now, wire=True)
    assert math.nextafter(due, math.inf) in panel_deadlines(bundle, panel, clock.now)
    before = store.recompute('chat')
    assert before['next_change_at'] <= math.nextafter(due, math.inf)
    assert 'left' in before['cards'][f'default/{task}']['detail']
    clock.now = math.nextafter(due, math.inf)
    store.run_once()
    overdue = store.get('chat')
    assert overdue['rev'] > before['rev']
    assert 'overdue by' in overdue['cards'][f'default/{task}']['detail']
    assert overdue['next_change_at'] <= due + 1800
    clock.now = due + 1800
    store.run_once()
    warning = store.get('chat')
    assert '⚠' in warning['cards'][f'default/{task}']['detail']
    assert warning['next_change_at'] > clock.now  # Freshly acquired source still has its own lease.


def fixed_inputs(db, board, store, monkeypatch, **fields):
    task = kb.create_task(board, title='Work', assignee='worker', session_id='chat')
    inputs = collect(db, 'chat')
    row = inputs['dependency_graph']['rows'][f'default/{task}']
    row.update(gateway=inputs['parts']['identity']['gateway'], profile='default', board='default')
    row.update(fields)
    monkeypatch.setattr(store, '_collect', lambda *a, **kw: deepcopy(inputs))
    return inputs, row, f'default/{task}'


@pytest.mark.parametrize('threshold,section,quiet', [(1200, 'running', True), (7200, 'stuck', False)])
def test_running_semantic_boundaries(db, board, store, clock, monkeypatch, threshold, section, quiet):
    import hermes_constants
    from pathlib import Path

    monkeypatch.setattr(hermes_constants, 'get_default_hermes_root', lambda *, home=None: Path(db.db_path).parent)
    task = kb.create_task(board, title='Build', assignee='worker', session_id='chat')
    assert kb.claim_task(board, task) is not None
    with kb.write_txn(board):
        board.execute('UPDATE task_runs SET last_heartbeat_at=? WHERE task_id=?', (clock.now, task))
    inputs = collect(db, 'chat')
    key = f'default/{task}'
    inputs['dependency_graph']['rows'][key]['activity_at'] = clock.now - threshold + 1
    monkeypatch.setattr(store, '_collect', lambda *a, **kw: deepcopy(inputs))
    before = store.recompute('chat')
    assert before['cards'][key]['section'] == 'running'
    assert before['next_change_at'] == clock.now + 1
    clock.now = before['next_change_at']
    store.run_once()
    after = store.get('chat')
    assert after['cards'][key]['section'] == section
    if quiet:
        assert after['cards'][key]['view']['quiet'] is True
    assert after['rev'] > before['rev']


def test_diagnostic_expires_without_a_new_dispatch_pass(db, board, store, clock, monkeypatch):
    from hermes_cli import kanban_nonrunning_reason as reasons

    _inputs, row, key = fixed_inputs(db, board, store, monkeypatch, status='ready')
    row['execution_observations'] = [{'version': 1,
        'identity': {'kind': 'card', 'work_id': row['id'], 'gateway': row['gateway'],
                     'profile': 'default', 'board': 'default'},
        'owner': {'gateway': row['gateway'], 'profile': 'default'}, 'state': 'unknown',
        'unknown_reason': 'no_run_identity', 'non_running_reason': {
            **reasons.describe('claim_deferred', 'usage_accounting_pending'),
            'freshness': 'current', 'observed_at': clock.now, 'valid_until': clock.now + 180,
            'evidence_ref': 'dispatch:fixture:default:uuid', 'source_revision': 'uuid'}}]
    before = store.recompute('chat')
    assert before['cards'][key]['section'] == 'stuck'
    assert before['next_change_at'] == clock.now + 180
    clock.now = before['next_change_at']
    store.run_once()
    after = store.get('chat')
    assert after['cards'][key]['section'] == 'ready'
    assert after['cards'][key]['view']['non_running_reason']['freshness'] == 'unknown'
    assert after['next_change_at'] is None


def test_recorded_decision_delivery_ages_on_store_timer(db, board, store, clock, monkeypatch):
    inputs, row, key = fixed_inputs(db, board, store, monkeypatch, status='blocked')
    at = clock.now
    inputs['requests'] = [{'requestId': 'answer', 'revision': 1, 'state': 'open',
        'owner': {'gatewayId': 'install:test', 'profile': 'default', 'storedSessionId': 'chat'},
        'title': 'Deploy?', 'choices': [{'id': 'yes', 'label': 'Ship'}],
        'resolution': {'choiceId': 'yes', 'recordedAt': datetime.fromtimestamp(at, UTC).isoformat()},
        'aliases': [{'type': 'kanban', 'id': row['id'], 'gatewayId': row['gateway'],
                     'profile': row['profile'], 'board': row['board']}]}]
    before = store.recompute('chat')
    assert before['next_change_at'] == pytest.approx(math.nextafter(at + 900, math.inf), abs=0.00001, rel=0)
    clock.now = before['next_change_at'] + 0.001
    store.run_once()
    after = store.get('chat')
    assert after['rev'] > before['rev']
    assert 'not delivered yet' in str(after['cards'][key]['view'])
    assert after['next_change_at'] is None


def test_spend_escalation_timer(db, board, store, clock, monkeypatch):
    _inputs, _row, key = fixed_inputs(db, board, store, monkeypatch, status='blocked',
        events=[{'kind': 'spend_budget_triaged', 'created_at': clock.now - 1, 'payload': {}},
                {'kind': 'spend_review_escalated', 'created_at': clock.now,
                 'payload': {'reason': 'review needed'}}])
    before = store.recompute('chat')
    assert before['next_change_at'] == clock.now + 1800
    clock.now = before['next_change_at']
    store.run_once()
    after = store.get('chat')
    assert after['cards'][key]['section'] == 'stuck'
    assert after['rev'] > before['rev']
    assert after['next_change_at'] is None
