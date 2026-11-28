"""Turn telemetry is context-only: never prompt input or an authorization."""
from contextvars import copy_context
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import Mock, patch

import pytest

from hermes_cli import web_turn_stages as stages


IDS = {'trace_id': 'a'*32, 'root_span_id': 'b'*16}


def test_optional_trace_validation_is_closed_and_identifier_only():
    assert stages.admit_trace({}) == {}
    assert stages.admit_trace({'latency_trace': None}) == {}
    assert stages.admit_trace({'latency_trace': IDS}) == {'latency_trace': IDS}
    for value in ({}, {**IDS, 'body': 'secret'}, {**IDS, 'trace_id': '0'*32},
                  {**IDS, 'root_span_id': 'b'*15}, {'trace_id': 'A'*32, 'root_span_id': 'b'*16}):
        with pytest.raises(ValueError):
            stages.admit_trace({'latency_trace': value})


def test_context_is_fenced_shared_across_threads_and_first_text_only():
    sink = Mock()
    assert stages.current() is None
    with patch.object(stages, 'journal', return_value=sink):
        with stages.turn_scope(IDS, session_id='session-1', profile='default'):
            trace = stages.current()
            with ThreadPoolExecutor(2) as pool:
                pool.submit(copy_context().run, stages.mark, 'model_admitted').result()
                pool.submit(copy_context().run, stages.mark, 'model_admitted').result()
            stages.first_text(None)
            stages.first_text('  ')
            stages.first_text('hello')
            stages.first_text('later')
            assert stages.current() is trace
        assert stages.current() is None
    assert [c.args[0] for c in sink.emit.call_args_list] == ['turn.model_admitted', 'turn.first_token']
    rows = [c.kwargs for c in sink.emit.call_args_list]
    assert {r['trace_id'] for r in rows} == {IDS['trace_id']}
    assert {r['parent_span_id'] for r in rows} == {IDS['root_span_id']}
    assert all(r['start_time_unix_nano'] == r['end_time_unix_nano'] for r in rows)
    assert 'hello' not in repr(rows)


def test_missing_trace_does_not_touch_journal_and_sink_failure_is_best_effort():
    with patch.object(stages, 'journal', side_effect=RuntimeError('unavailable')) as journal:
        with stages.turn_scope(None):
            stages.mark('model_admitted')
            stages.first_text('text')
        journal.assert_not_called()
        with stages.turn_scope(IDS):
            stages.mark('model_admitted')
            stages.first_text('text')
        assert journal.call_count == 2


def test_nested_scope_resets_and_closed_scope_rejects_late_callback():
    sink = Mock()
    with patch.object(stages, 'journal', return_value=sink):
        with stages.turn_scope(IDS):
            outer = stages.current()
            with stages.turn_scope(None):
                assert stages.current() is None
            assert stages.current() is outer
        outer.mark('first_token')
    sink.emit.assert_not_called()
