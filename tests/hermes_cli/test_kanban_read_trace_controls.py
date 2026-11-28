"""Diagnostic ownership, failure, privacy and transaction compatibility controls."""
import sqlite3
import threading
import weakref
from unittest.mock import Mock

import pytest

from hermes_cli import kanban_read_trace as trace

_REAL_THREAD = threading.Thread


@pytest.fixture
def tracing(monkeypatch):
    workers = []

    class Worker:
        def __init__(self, **kwargs):
            workers.append(kwargs)
        def start(self):
            pass

    monkeypatch.setenv('HERMES_KANBAN_READ_TRACE', '1')
    monkeypatch.setattr(trace, '_pending', {})
    monkeypatch.setattr(trace, '_worker', None)
    monkeypatch.setattr(trace, '_condition', threading.Condition())
    monkeypatch.setattr(trace, '_dropped', 0)
    monkeypatch.setattr(trace, '_unavailable', 0)
    monkeypatch.setattr(trace.threading, 'Thread', Worker)
    return workers


def test_disabled_has_no_stack_or_thread_work(monkeypatch):
    monkeypatch.delenv('HERMES_KANBAN_READ_TRACE', raising=False)
    monkeypatch.setattr(trace, '_origin', Mock(side_effect=AssertionError('stack captured')))
    monkeypatch.setattr(trace.threading, 'Thread', Mock(side_effect=AssertionError('thread started')))
    conn = sqlite3.connect(':memory:')
    statements = []
    conn.set_trace_callback(statements.append)
    try:
        with trace.transaction(conn, source='counts'):
            assert conn.in_transaction
        assert statements == ['BEGIN', 'COMMIT']
        assert not conn.in_transaction
    finally:
        conn.close()


@pytest.mark.parametrize('failure', ['begin', 'body', 'commit'])
def test_original_error_order_and_completion(monkeypatch, failure):
    monkeypatch.delenv('HERMES_KANBAN_READ_TRACE', raising=False)
    statements = []
    error = ValueError('original')

    class Connection:
        def execute(self, statement):
            statements.append(statement)
            if statement.lower() == failure:
                raise error

    with pytest.raises(ValueError) as caught:
        with trace.transaction(Connection(), source='counts'):
            if failure == 'body':
                raise error
    assert caught.value is error
    assert statements == (['BEGIN'] if failure == 'begin' else ['BEGIN', 'COMMIT'])


def test_commit_error_takes_precedence_and_cancels(tracing):
    conn = Mock()
    conn.execute.side_effect = [None, sqlite3.OperationalError('commit failed')]
    with pytest.raises(sqlite3.OperationalError, match='commit failed'):
        with trace.transaction(conn, source='counts'):
            assert len(trace._pending) == 1
            raise ValueError('body failed')
    assert not trace._pending


def test_failed_begin_never_arms(monkeypatch, tracing):
    arm = Mock()
    monkeypatch.setattr(trace, '_arm', arm)
    conn = Mock()
    conn.execute.side_effect = sqlite3.OperationalError('begin failed')
    with pytest.raises(sqlite3.OperationalError, match='begin failed'):
        with trace.transaction(conn, source='counts'):
            pytest.fail('entered failed transaction')
    arm.assert_not_called()
    assert conn.execute.call_count == 1


def test_short_span_cancels_and_registry_retains_no_connection(tracing):
    class Connection:
        def execute(self, statement):
            pass

    conn = Connection()
    reference = weakref.ref(conn)
    with trace.transaction(conn, source='counts'):
        captured = next(iter(trace._pending.values()))
    del conn
    assert reference() is None
    assert not trace._pending
    assert tracing[0]['daemon'] is True and tracing[0]['target'] is trace._monitor
    assert all(isinstance(value, (str, int, tuple)) for value in captured[1])


def test_saturation_bounds_records_one_worker_and_never_logs_on_reader(monkeypatch, tracing):
    warning = Mock(side_effect=AssertionError('logging on reader'))
    monkeypatch.setattr(trace._log, 'warning', warning)
    tokens = [object() for _ in range(69)]
    for token in tokens:
        trace._arm(token, object(), 'counts')
    assert len(tracing) == 1
    assert len(trace._pending) == 64 and trace._dropped == 5
    warning.assert_not_called()
    trace._disarm(tokens[0])
    trace._arm(tokens[-1], object(), 'counts')
    assert tokens[-1] in trace._pending and len(trace._pending) == 64


@pytest.mark.parametrize('failure', ['origin', 'start'])
@pytest.mark.parametrize('exception_type', [RuntimeError, KeyboardInterrupt])
def test_setup_failure_preserves_commit_and_cancellation(monkeypatch, tracing, failure, exception_type):
    error = exception_type('observer failed')
    warning = Mock(side_effect=AssertionError('logging on reader'))
    monkeypatch.setattr(trace._log, 'warning', warning)
    if failure == 'origin':
        monkeypatch.setattr(trace, '_origin', Mock(side_effect=error))
    else:
        monkeypatch.setattr(trace._worker.__class__ if trace._worker else trace.threading.Thread,
                            'start', Mock(side_effect=error))
    conn = Mock()
    if exception_type is KeyboardInterrupt:
        with pytest.raises(KeyboardInterrupt) as caught:
            with trace.transaction(conn, source='counts'):
                pytest.fail('cancelled setup entered body')
        assert caught.value is error
    else:
        with trace.transaction(conn, source='counts'):
            pass
    assert [call.args[0] for call in conn.execute.call_args_list] == ['BEGIN', 'COMMIT']
    assert trace._unavailable == 1 and not trace._pending
    warning.assert_not_called()
    if failure == 'start' and exception_type is KeyboardInterrupt:
        # start may already have created its OS thread: do not start another.
        with trace.transaction(conn, source='counts'):
            pass
        assert len(tracing) == 1


class StopMonitor(Exception):
    pass


def test_monitor_reports_losses_once_outside_reader(monkeypatch, tracing, caplog):
    monkeypatch.setattr(trace, '_dropped', 3)
    monkeypatch.setattr(trace, '_unavailable', 2)
    monkeypatch.setattr(trace._condition, 'wait', Mock(side_effect=StopMonitor))
    with pytest.raises(StopMonitor):
        trace._monitor()
    assert len(caplog.records) == 1
    assert caplog.records[0].args == (3, 2)


def test_blocked_logger_does_not_block_disarm_or_another_reader(monkeypatch, tracing):
    entered, release = threading.Event(), threading.Event()
    monkeypatch.setattr(trace, '_dropped', 1)
    monkeypatch.setattr(trace._condition, 'wait', Mock(side_effect=StopMonitor))

    def warning(*_):
        entered.set()
        assert release.wait(5)

    def monitor():
        try:
            trace._monitor()
        except StopMonitor:
            pass

    monkeypatch.setattr(trace._log, 'warning', warning)
    worker = _REAL_THREAD(target=monitor)
    worker.start()
    finished = threading.Event()
    failures = []

    def read():
        try:
            conn = Mock()
            with trace.transaction(conn, source='counts'):
                pass
            assert [call.args[0] for call in conn.execute.call_args_list] == ['BEGIN', 'COMMIT']
            assert not trace._pending
        except BaseException as exc:
            failures.append(exc)
        finally:
            finished.set()

    reader = _REAL_THREAD(target=read)
    try:
        assert entered.wait(5)
        reader.start()
        completed_while_logger_blocked = finished.wait(2)
    finally:
        release.set()
        worker.join(5)
        if reader.ident is not None:
            reader.join(5)
    assert completed_while_logger_blocked and not failures
    assert not worker.is_alive() and not reader.is_alive()


def test_expired_record_sampled_once_and_short_record_disarmed(monkeypatch, tracing):
    monkeypatch.setattr(trace.time, 'monotonic', lambda: 100)
    old, new = object(), object()
    trace._pending.update({old: (90, ('old',)), new: (91, ('new',))})
    with trace._condition:
        now, due = trace._sample()
    assert now == 100 and due == [(old, 90, ('old',))]
    trace._disarm(new)
    with trace._condition:
        assert trace._sample() == (100, [])


def test_logging_failure_does_not_kill_monitor(monkeypatch, tracing):
    monkeypatch.setattr(trace, '_dropped', 1)
    monkeypatch.setattr(trace._log, 'warning', Mock(side_effect=RuntimeError('broken handler')))
    monkeypatch.setattr(trace._condition, 'wait', Mock(side_effect=StopMonitor))
    with pytest.raises(StopMonitor):
        trace._monitor()
    assert trace._log.warning.call_count == 1


def test_sample_after_commit_before_disarm_is_only_registry_evidence(monkeypatch, tracing):
    monkeypatch.setattr(trace, '_AFTER_S', 0)
    conn = sqlite3.connect(':memory:')
    original_disarm = trace._disarm
    sampled = []

    def disarm(token):
        assert not conn.in_transaction
        with trace._condition:
            _, due = trace._sample()
        assert len(due) == 1 and due[0][0] is token
        sampled.append(due)
        original_disarm(token)

    monkeypatch.setattr(trace, '_disarm', disarm)
    try:
        with trace.transaction(conn, source='counts'):
            assert conn.in_transaction
        assert sampled and not trace._pending
    finally:
        conn.close()


def test_stack_is_bounded_detached_and_excludes_source_text():
    sensitive_local = 'PRIVATE_SQL_VALUE'
    origin = trace._origin()
    assert 0 < len(origin) <= 16
    assert all('/' not in filename and '\\' not in filename for filename, _, _ in origin)
    assert sensitive_local not in repr(origin)
    assert all(isinstance(line, int) and isinstance(function, str) for _, line, function in origin)
