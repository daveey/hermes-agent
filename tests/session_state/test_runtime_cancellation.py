"""Cancellation is terminal retained evidence, never stale live proof. [daveey]"""
from copy import deepcopy

import pytest

from hermes_session_state_collect import collect
from hermes_session_state_reducer import reduce
from hermes_session_state_runtime import collect_runtime
import hermes_session_state_runtime as runtime


@pytest.mark.parametrize('kind,field', [('process', 'processes'), ('subagent', 'subagents')])
@pytest.mark.parametrize('spelling', ['canceled', 'cancelled'])
def test_cancelled_runtime_is_retained_without_live_renewal(db, store, clock, monkeypatch, kind, field, spelling):
    inputs = collect(db, 'chat')
    parts = inputs['parts']
    parts[field] = [{'id': kind + ':cancelled-work', 'state': spelling, 'at': clock.now}]
    cached = {'id': 'cancelled-work', 'gateway': parts['identity']['gateway'], 'profile': 'default',
              'execution_observations': [{'state': 'running', 'valid_until': clock.now + 1000}]}
    monkeypatch.setattr(runtime, '_processes' if kind == 'process' else '_children', lambda *a: [deepcopy(cached)])
    inputs['runtime'], errors = collect_runtime(db, parts)
    assert not errors
    assert 'execution_observations' not in inputs['runtime'][field][0]
    saved = deepcopy(inputs)
    result = reduce(inputs, now=clock.now).to_dict()
    rows = [r for r in result['sections']['stuck'] if r['kind'] == kind]
    assert len(rows) == 1
    assert rows[0]['evidence_state'] == 'cancelled'
    assert rows[0]['detail'] == 'cancelled'
    assert result['session']['mode'] == 'idle'
    assert result['header']['status'] == 'stuck'
    assert result['next_change_at'] is None
    assert any(f['id'] == kind + ':cancelled-work' and f['state'] == 'cancelled'
               for f in result['settlement']['failures'])
    assert inputs == saved
