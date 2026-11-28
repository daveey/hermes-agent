"""Successful successor settlement must agree with runtime rows. [daveey]"""
from copy import deepcopy

import pytest

from hermes_session_state_collect import collect
from hermes_session_state_reducer import reduce


def _failed_process(db):
    inputs = collect(db, 'chat')
    parts = inputs['parts']
    parts.update(generation=2, since=200, started=True,
                 turn={'state': 'completed', 'generation': 2},
                 processes=[{'id': 'process:old', 'state': 'failed', 'at': 100}])
    inputs['runtime'] = {'processes': [{'id': 'old', 'runtime_state': 'failed',
                                      **parts['identity']}], 'subagents': []}
    return inputs


def test_successful_successor_retires_failed_process_presentation(db):
    inputs = _failed_process(db)
    before = deepcopy(inputs)
    result = reduce(inputs, now=300)
    assert result.settlement['failures'] == []
    assert result.header.status == 'done'
    assert result.sections['stuck'] == []
    row = result.sections['done'][0]
    assert row['id'] == 'old'
    assert row['evidence_state'] == 'failed'  # History is not rewritten as successful execution.
    assert 'successful later turn' in row['detail']
    assert result.header.counts['stuck'] == 0
    assert result.header.counts['done'] == 1
    assert result.header.pips == [{'section': 'done', 'count': 1}]
    assert inputs == before
    assert reduce(inputs, now=300).to_dict() == result.to_dict()


@pytest.mark.parametrize(('path', 'value'), [
    (('parts', 'turn', 'state'), 'running'),
    (('parts', 'turn', 'generation'), 3),
    (('errors', 'runtime:process'), 'read_failed'),
    (('parts', 'processes', 0, 'at'), 250),
    (('parts', 'processes', 0, 'at'), 0),
    (('parts', 'subagents'), [{'id': 'subagent:child', 'state': 'failed'}]),
])
def test_failure_not_retired_without_successor_proof(db, path, value):
    inputs = _failed_process(db)
    target = inputs
    for key in path[:-1]:
        target = target[key]
    target[path[-1]] = value
    result = reduce(inputs, now=300)
    assert result.header.status == 'stuck'
    assert result.sections['stuck'][0]['id'] == 'old'
    assert result.settlement['failures']


@pytest.mark.parametrize('state', ['running', 'failed'])
def test_foreign_turn_does_not_own_session_mode(db, state):
    inputs = collect(db, 'chat')
    parts = inputs['parts']
    parts['turn'] = {'state': state, 'generation': parts['generation'] + 1}
    result = reduce(inputs, now=300)
    assert result.session.mode == 'idle'


def test_real_collector_store_successor_and_failed_read(db, store, registry, monkeypatch):
    import time
    from tools.process_registry import ProcessSession
    import hermes_session_state_runtime as runtime

    failed_at = time.time() - 30
    registry._finished['proc_old'] = ProcessSession(
        id='proc_old', command='check', task_id='default', parent_session_id='chat',
        exited=True, exit_code=1, exited_at=failed_at, started_at=failed_at - 10)
    first = store.recompute('chat')
    assert first['header']['status'] == 'stuck'
    assert first['settlement']['failures']
    db.append_message('chat', 'user', 'Try again')
    pending = store.recompute('chat')
    assert pending['header']['status'] == 'stuck'
    db.append_message('chat', 'assistant', 'Checked successfully')
    with monkeypatch.context() as scoped:
        def unavailable(*args):
            raise OSError('runtime unavailable')
        scoped.setattr(runtime, '_processes', unavailable)
        unknown = store.recompute('chat')
    assert unknown['header']['status'] == 'stuck'
    assert unknown['settlement']['failures']
    done = store.recompute('chat')
    assert done['header']['status'] == 'done'
    assert done['sections']['stuck'] == []
    assert done['sections']['done'][0]['evidence_state'] == 'failed'
    assert done['settlement']['failures'] == []
    assert store.get('chat')['rev'] == done['rev']
    assert store.recompute('chat')['rev'] == done['rev']


def test_current_turn_keeps_session_mode(db):
    inputs = collect(db, 'chat')
    for state in ('running', 'failed'):
        inputs['parts']['turn'] = {'state': state, 'generation': inputs['parts']['generation']}
        assert reduce(inputs, now=300).session.mode == state
