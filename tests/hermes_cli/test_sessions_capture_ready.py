"""Ready gate: the child's start has its own bound; the capture budget starts at its ready byte.

Real private children throughout (no transport fakes). Fake children speak the wire by hand.
"""
import json
import os
import select
import struct
import subprocess
import sys
import threading
import time

import pytest

from hermes_cli import loop_accounting
from hermes_cli import sessions_capture_process as module
from hermes_cli._startup_fast import project_root_str
from hermes_cli.sessions_capture_process import READY_ENV, CaptureProcess, CaptureUnavailable
from tests.hermes_cli.test_sessions_capture_process import command
from tests.waiting import wait_until

pytestmark = pytest.mark.platforms('linux')
ROOT = project_root_str()


def child(*, start=0.0, work=0.0, ready=True, marker='R', body=b'{"sessions":[{"id":"real-row"}]}'):
    """A child that starts for ``start`` s, sends the ready byte when its env asks (and ``ready``),
    then reads the request and works for ``work`` s before its one frame."""
    return command(
        'import os, struct, sys, time\n'
        f'time.sleep({start!r})\n'
        f'if {ready!r} and os.environ.get({READY_ENV!r}) == "1":\n'
        f'    sys.stdout.buffer.write({marker.encode()!r}); sys.stdout.buffer.flush()\n'
        'sys.stdin.buffer.read()\n'
        f'time.sleep({work!r})\n'
        f'body = {body!r}\n'
        'sys.stdout.buffer.write(struct.pack("!I", len(body)) + body); sys.stdout.buffer.flush()\n')


def stat():
    return dict(loop_accounting.counters().get('sessions.capture.child', {}))


@pytest.fixture
def spawns(monkeypatch):
    children = []
    spawn = module.spawn_owned

    def spawned(*args, **kwargs):
        children.append((spawn(*args, **kwargs), kwargs.get('env')))
        return children[-1][0]
    monkeypatch.setattr(module, 'spawn_owned', spawned)
    yield children
    for process, _ in children:
        if process.poll() is None:
            process.kill()
        process.wait(5)


def test_capture_budget_starts_when_the_child_is_ready(spawns):
    # 0.7 s start + 0.7 s capture against a 1 s budget: one shared budget times out (the code before
    # the gate, which ignores ``ready_byte``); with the gate each part is inside its own bound.
    capture = CaptureProcess(seconds=1, command=child(start=.7, work=.7))
    capture.ready_byte = True
    started = time.monotonic()
    body = capture('sessions', {})
    assert json.loads(body)['sessions'][0]['id'] == 'real-row'
    assert .6 <= capture.last_ready_wait < 1
    assert time.monotonic() - started >= 1.3
    assert capture._child is None
    capture.close()


def test_without_the_gate_start_and_capture_share_one_budget(spawns):
    capture = CaptureProcess(seconds=1, command=child(start=.7, work=.7), ready_byte=False)
    with pytest.raises(CaptureUnavailable, match='timeout'):
        capture('sessions', {})
    assert capture.last_ready_wait == 0.0
    assert READY_ENV not in spawns[0][1]


def test_capture_many_elapsed_check_excludes_only_the_ready_wait(spawns):
    results = json.dumps({'results': [{'body': {'sessions': []}}]}).encode()
    capture = CaptureProcess(seconds=1, command=child(start=.7, work=.7, body=results), ready_byte=True)
    assert capture.capture_many([('sessions', {})]) == [b'{"sessions":[]}']
    assert capture.last_ready_wait >= .6
    # The capture work itself is still held to the budget.
    slow = CaptureProcess(seconds=1, command=child(start=0, work=1.3, body=results), ready_byte=True)
    with pytest.raises(CaptureUnavailable, match='timeout'):
        slow.capture_many([('sessions', {})])


def test_a_start_beyond_its_bound_is_start_timeout_reaped_and_accounted_once(spawns):
    capture = CaptureProcess(seconds=.5, command=child(start=30), ready_byte=True)
    before = stat()
    started = time.monotonic()
    with pytest.raises(CaptureUnavailable, match='start_timeout'):
        capture('sessions', {})
    assert time.monotonic() - started < 3
    process = spawns[0][0]
    assert process.poll() is not None and capture._child is None
    after = stat()
    assert after.get('runs', 0) - before.get('runs', 0) == 1
    assert after.get('errors', 0) - before.get('errors', 0) == 1
    # The reader recovers: the next capture gets a fresh child.
    capture.command = child()
    assert json.loads(capture('sessions', {}))['sessions'][0]['id'] == 'real-row'
    capture.close()


@pytest.mark.parametrize('code,reason', [
    (command('import sys, os; sys.stdin.buffer.read(); os._exit(3)'), 'crash_or_truncated_frame'),
    (child(marker='X'), 'protocol'),
])
def test_eof_or_a_wrong_byte_before_ready_is_typed(spawns, code, reason):
    capture = CaptureProcess(seconds=5, command=code, ready_byte=True)
    with pytest.raises(CaptureUnavailable) as error:
        capture('sessions', {})
    assert error.value.reason == reason and capture._child is None


def test_an_older_worker_without_the_ready_byte_is_refused_at_once(spawns):
    # Update skew (rollback): the request is written first, so the old worker answers with its frame
    # (first byte 0x00) and the reader refuses it, instead of both sides waiting out the bound.
    capture = CaptureProcess(seconds=5, command=child(ready=False), ready_byte=True)
    started = time.monotonic()
    with pytest.raises(CaptureUnavailable, match='protocol'):
        capture('sessions', {})
    assert time.monotonic() - started < 2.5


def test_the_flag_is_set_or_removed_at_every_spawn(spawns, monkeypatch):
    # An inherited value never reaches a reader that does not expect the byte.
    monkeypatch.setenv(READY_ENV, '1')
    plain = CaptureProcess(seconds=5, command=child(), ready_byte=False)
    assert json.loads(plain('sessions', {}))['sessions'][0]['id'] == 'real-row'
    gated = CaptureProcess(seconds=5, command=child(), ready_byte=True)
    assert json.loads(gated('sessions', {}))['sessions'][0]['id'] == 'real-row'
    assert [env.get(READY_ENV) for _, env in spawns] == [None, '1']


def test_the_default_reader_is_gated_and_the_rollback_switch_turns_it_off(monkeypatch):
    monkeypatch.delenv('HERMES_SESSIONS_CAPTURE_READY_GATE', raising=False)
    assert CaptureProcess().ready_byte is True
    assert CaptureProcess(command=['x']).ready_byte is False
    monkeypatch.setenv('HERMES_SESSIONS_CAPTURE_READY_GATE', '0')
    assert CaptureProcess().ready_byte is False


def test_a_standby_is_already_ready_when_its_capture_starts(spawns, monkeypatch):
    monkeypatch.setattr(module, '_generation', lambda: 'boot')
    capture = CaptureProcess(seconds=1, command=child(start=.7, work=.5), ready_byte=True)
    capture.prepare()
    # The standby starts while no capture is running: wait until its ready byte is in the pipe.
    standby = capture._standby
    assert standby is not None
    fd = standby.child.stdout.fileno()
    wait_until(lambda: select.select([fd], [], [], 0)[0], timeout=30, what='standby ready byte')
    assert json.loads(capture('sessions', {}))['sessions'][0]['id'] == 'real-row'
    assert capture.last_ready_wait < .3
    capture.close()


def test_close_during_the_ready_wait_stops_and_accounts_the_child_once(spawns):
    capture = CaptureProcess(seconds=30, command=child(start=30), ready_byte=True)
    before = stat()
    errors = []

    def run():
        try:
            capture('sessions', {})
        except CaptureUnavailable as error:
            errors.append(error.reason)
    thread = threading.Thread(target=run)
    thread.start()
    wait_until(lambda: capture._child is not None, what='child waiting to start')
    capture.close()
    thread.join(5)
    assert not thread.is_alive() and errors and capture._child is None
    assert spawns[0][0].poll() is not None
    assert stat().get('runs', 0) - before.get('runs', 0) == 1


# The real worker with stand-in readers: the byte comes after its imports, only when asked, and
# the flag is gone from its environment before the reader runs.
STUB_WORKER = '''
import importlib.abc, importlib.util, os, sys
class Readers(importlib.abc.MetaPathFinder, importlib.abc.Loader):
    def find_spec(self, name, path=None, target=None):
        if name == 'hermes_cli.web_routers.profiles':
            return importlib.util.spec_from_loader(name, self)
    def exec_module(self, module):
        print('import-time noise')
        def sidebar(**selector): return {}
        sidebar.__wrapped__ = sidebar
        module.get_profiles_sessions = lambda **selector: {'sessions': [
            {'id': 'stub-row', 'flag': os.environ.get('HERMES_SESSIONS_CAPTURE_READY')}]}
        module.get_profiles_sessions_sidebar = module.get_profiles_session_stamps = sidebar
sys.meta_path.insert(0, Readers())
from hermes_cli import sessions_capture_worker
raise SystemExit(sessions_capture_worker.main())
'''


@pytest.mark.parametrize('asked', [True, False])
def test_the_worker_sends_one_ready_byte_only_when_asked(asked):
    env = {key: value for key, value in os.environ.items() if key != READY_ENV}
    if asked:
        env[READY_ENV] = '1'
    request = json.dumps({'name': 'sessions', 'selector': {}}).encode()
    done = subprocess.run([sys.executable, '-c', STUB_WORKER], cwd=ROOT, env=env,
                          input=struct.pack('!I', len(request)) + request,
                          capture_output=True, timeout=120, check=False)
    assert done.returncode == 0, done.stderr[-2000:]
    stdout = done.stdout
    if asked:
        assert stdout[:1] == b'R'
        stdout = stdout[1:]
    size = struct.unpack('!I', stdout[:4])[0]
    assert len(stdout) == 4 + size
    assert json.loads(stdout[4:]) == {'sessions': [{'id': 'stub-row', 'flag': None}]}
    assert b'import-time noise' in done.stderr


# SessionsSource: the elapsed budget starts after the reader's ready wait; duty never excludes it.
@pytest.fixture
def owner(monkeypatch):
    from types import SimpleNamespace
    from hermes_cli import sessions_native_source as source_module
    from hermes_cli.fact_contract import Scope, SourceId
    from hermes_cli.fact_store import FactStore
    from hermes_cli.sessions_native_source import SessionsSource
    clock = [100.]
    monkeypatch.setattr(source_module.time, 'monotonic', lambda: clock[0])
    monkeypatch.setattr(source_module.time, 'time', lambda: clock[0])
    state = {'start': 0., 'work': 0.}

    def many(views):
        clock[0] += state['start'] + state['work']
        return [b'{"sessions":[]}' for _ in views]
    result = SessionsSource(FactStore(), SourceId(Scope('install', 'scope'), 'sessions.display', 'test'), [],
                            lambda *view: b'', capture_many=many, ready_wait=lambda: state['start'])
    result._watch = SimpleNamespace(check=lambda: None, close=lambda: None)
    result._wake = lambda: None
    return result, clock, state


@pytest.mark.parametrize('start,work,ok', [(4., 3., True), (0., 6., False), (4., 6., False)])
def test_source_budget_starts_at_readiness_but_duty_charges_the_start(owner, start, work, ok):
    from hermes_cli.fact_capture import CaptureBudget
    source, _clock, state = owner
    state.update(start=start, work=work)
    source.demand('sessions', {'id': 'one'})
    capture = source.capture(None, CaptureBudget(max_bytes=4096, max_seconds=5))
    assert (capture.fact.error_code is None) == ok
    # The whole wall, start included, paces the next capture: duty stays <= 50%.
    assert source._next_capture == 100. + 2 * (start + work)


def test_an_unreadable_ready_wait_keeps_the_stricter_budget(owner):
    from hermes_cli.fact_capture import CaptureBudget
    source, _clock, state = owner
    state.update(start=4., work=3.)
    source.ready_wait = lambda: 1 / 0
    source.demand('sessions', {'id': 'one'})
    capture = source.capture(None, CaptureBudget(max_bytes=4096, max_seconds=5))
    assert capture.fact.error_code == 'sessions_capture_failed'


@pytest.mark.parametrize('wait', [float('inf'), float('nan'), -3.])
def test_a_nonfinite_or_negative_ready_wait_keeps_the_stricter_budget(owner, wait):
    from hermes_cli.fact_capture import CaptureBudget
    source, _clock, state = owner
    state.update(start=4., work=3.)
    source.ready_wait = lambda: wait
    source.demand('sessions', {'id': 'one'})
    capture = source.capture(None, CaptureBudget(max_bytes=4096, max_seconds=5))
    assert capture.fact.error_code == 'sessions_capture_failed'


def test_the_ready_record_names_only_the_wait_beside_the_fixed_timing_record(owner, caplog):
    from types import SimpleNamespace
    from hermes_cli.fact_capture import CaptureBudget
    source, _clock, state = owner
    state.update(start=2., work=1.)
    timing = []
    source._timings = SimpleNamespace(pid=7, instance='i', emit=lambda event, **fields: timing.append(fields))
    source.demand('sessions', {'id': 'one'})
    with caplog.at_level('INFO', logger='hermes_cli.sessions_capture_ready'):
        source.capture(None, CaptureBudget(max_bytes=4096, max_seconds=5))
    assert set(timing[0]) == {'seq', 'serial_first', 'serial_last', 'selected', 'failed',
                              'started', 'ended', 'notbefore'}
    assert timing[0]['ended'] - timing[0]['started'] == 3.
    [record] = [json.loads(r.getMessage()) for r in caplog.records if r.name == 'hermes_cli.sessions_capture_ready']
    assert record == {'event': 'sessions.capture.ready', 'pid': 7, 'instance': 'i', 'seq': 1, 'ready_wait': 2.}


def test_the_runtime_wires_the_readers_ready_wait_into_its_source(tmp_path):
    from hermes_cli.sessions_native_startup import SessionsRuntime
    from hermes_cli.web_routers import profiles
    targets = [('default', tmp_path)]
    reader = CaptureProcess(command=['unused'])
    runtime = SessionsRuntime(profiles, targets, capture_reader=reader)
    reader.last_ready_wait = 1.25
    wired = runtime.source.ready_wait
    assert wired is not None and wired() == 1.25
    plain = SessionsRuntime(profiles, targets, capture_reader=lambda name, selector: b'{}')
    assert plain.source.ready_wait is None
