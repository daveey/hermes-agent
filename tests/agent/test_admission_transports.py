"""Real stdio / WebSocket / CLI Ctrl-C Stop must never start a final-admission judge.

The gate uses the real auxiliary client against a recording loopback provider. No
interrupt predicate, agent builder, gate dispatcher or provider routing is patched.
"""
import contextlib
from http.server import ThreadingHTTPServer
import io
import json
import os
from pathlib import Path
import queue
import select
import signal
import sqlite3
import subprocess
import sys
import threading

import pytest

from agent.final_admission.runtime import WITHHELD
from tests.e2e.core.dashboard import _reaper
from tests.fixtures.child_env import hermes_child_env
from tests.gateway.fixtures.local_recovery_probe import Model, seed_offline_models_dev
from tests.waiting import wait_until

ROOT = Path(__file__).resolve().parents[2]
PLUGIN = '''
import json
from pathlib import Path
from hermes_constants import get_hermes_home
from agent.auxiliary_client import call_llm
HOME = get_hermes_home()
def gate(hold_budget, interrupt_requested=False, **kwargs):
    with (HOME / 'judges.jsonl').open('a') as out:
        out.write(json.dumps([hold_budget, interrupt_requested]) + '\\n')
    call_llm(task='admission_test', provider='custom', model='aux-judge',
             base_url=BASE_URL, api_key='loopback-only', api_mode='chat_completions',
             messages=[{'role': 'user', 'content': 'Judge the private candidate.'}],
             max_tokens=10, timeout=10)
    return {'hold': True, 'nudge': 'Private revision instruction.'}
def register(ctx):
    ctx.register_hook('pre_final_gate', gate)
    (HOME / 'gate-registered').touch()
'''


class AdmissionModel(Model):
    def do_POST(self):
        raw = self.rfile.read(int(self.headers['Content-Length']))
        body = json.loads(raw)
        if body.get('model') == 'main-test':
            self.server.blocked.set()
            assert self.server.release.wait(60)
        self.rfile = io.BytesIO(raw)
        super().do_POST()


@pytest.fixture
def transport(tmp_path):
    home = tmp_path / 'home'
    home.mkdir()
    peer = ThreadingHTTPServer(('127.0.0.1', 0), AdmissionModel)
    peer.requests = []
    peer.blocked, peer.release = threading.Event(), threading.Event()
    worker = threading.Thread(target=peer.serve_forever)
    worker.start()
    url = f'http://127.0.0.1:{peer.server_port}/v1'
    plugin = home / 'plugins' / 'admission-test'
    plugin.mkdir(parents=True)
    (plugin / 'plugin.yaml').write_text('name: admission-test\nversion: 1.0.0\n')
    (plugin / '__init__.py').write_text('BASE_URL = ' + repr(url) + '\n' + PLUGIN)
    config = dict(model=dict(provider='custom', default='main-test', base_url=url),
                  plugins=dict(enabled=['admission-test']), agent=dict(max_turns=1),
                  memory=dict(memory_enabled=False, user_profile_enabled=False),
                  compression=dict(enabled=False), checkpoints=dict(enabled=False),
                  curator=dict(enabled=False), terminal=dict(cwd=str(home)),
                  auxiliary=dict(title_generation=dict(enabled=False)),
                  updates=dict(check=False), platform_toolsets=dict(cli=[], tui=[], desktop=[]))
    (home / 'config.yaml').write_text(json.dumps(config))
    seed_offline_models_dev(home)
    env = hermes_child_env(('PATH', 'LANG', 'TZ'), HOME=str(home), HERMES_HOME=str(home),
                          PYTHONPATH=str(ROOT), PYTHONUNBUFFERED='1', OPENAI_API_KEY='loopback-only',
                          OPENAI_BASE_URL=url, HERMES_VERIFY_ON_STOP='0', TERM='xterm-256color')
    _reaper.adopt_orphans()
    try:
        yield home, peer, env
    finally:
        peer.release.set()
        _reaper.reap(_reaper.with_home(home), timeout=0)
        _reaper.release_orphans()
        peer.shutdown()
        peer.server_close()
        worker.join(10)
        assert not worker.is_alive()


class Frames:
    def __init__(self, process):
        self.process, self.ws = process, None
        self.frames, self.queue = [], queue.Queue()
        self.reader = threading.Thread(target=self.read)
        self.reader.start()

    def read(self):
        for line in self.process.stdout:
            try:
                self.queue.put(json.loads(line))
            except ValueError:
                continue
        self.queue.put({'eof': True})

    def receive(self):
        frame = json.loads(self.ws.recv(timeout=60)) if self.ws else self.queue.get(timeout=60)
        self.frames.append(frame)
        assert not frame.get('eof'), self.frames
        return frame

    def until(self, predicate):
        for frame in self.frames:
            if predicate(frame):
                return frame
        for _ in range(500):
            frame = self.receive()
            if predicate(frame):
                return frame
        raise AssertionError(self.frames)

    def rpc(self, method, **params):
        rid = len(self.frames) + 1
        message = json.dumps(dict(jsonrpc='2.0', id=rid, method=method, params=params))
        if self.ws:
            self.ws.send(message)
        else:
            self.process.stdin.write(message + '\n')
            self.process.stdin.flush()
        result = self.until(lambda f: f.get('id') == rid)
        assert 'error' not in result, result
        return result['result']


@contextlib.contextmanager
def client(home, env, route):
    argv = (['-m', 'tests.fixtures.pytest_module', 'tui_gateway.entry'] if route == 'stdio'
            else ['-m', 'tests.fixtures.pytest_script', str(Path(__file__).with_name('admission_transport_child.py'))])
    with (home / 'client.log').open('w') as errors:
        proc = subprocess.Popen([sys.executable, *argv], cwd=home, env=env, text=True,
                                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=errors)
        frames = Frames(proc)
        try:
            if route == 'ws':
                from websockets.sync.client import connect
                port = frames.receive()['port']
                frames.ws = connect(f'ws://127.0.0.1:{port}/api/ws', open_timeout=60)
            frames.until(lambda f: f.get('params', {}).get('type') == 'gateway.ready')
            yield frames
        finally:
            if frames.ws:
                frames.ws.close()
            proc.terminate()
            try:
                proc.wait(15)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(15)
            frames.reader.join(10)
            assert not frames.reader.is_alive()


def assert_private(home, visible):
    assert 'RECOVERY_ACK_BLOCK_STARTED' not in visible
    assert 'Private revision instruction.' not in visible
    with sqlite3.connect(f'file:{home / "state.db"}?mode=ro', uri=True) as db:
        persisted = str(db.execute('SELECT content FROM messages').fetchall())
    assert 'RECOVERY_ACK_BLOCK_STARTED' not in persisted
    assert 'Private revision instruction.' not in persisted


@pytest.mark.platforms('linux')
@pytest.mark.parametrize('route', ['stdio', 'ws'])
@pytest.mark.parametrize('stop', [True, False])
def test_terminal_stop_and_non_stop_zero_budget(transport, route, stop):
    home, peer, env = transport
    with client(home, env, route) as frames:
        sid = frames.rpc('session.create', source='desktop' if route == 'ws' else 'tui', cwd=str(home))['session_id']
        frames.rpc('prompt.submit', session_id=sid, text='BLOCK_STARTED')
        assert peer.blocked.wait(60), (home / 'client.log').read_text()
        assert (home / 'gate-registered').exists()
        if stop:
            assert frames.rpc('session.interrupt', session_id=sid)['status'] == 'interrupted'
        peer.release.set()
        done = frames.until(lambda f: f.get('params', {}).get('type') == 'message.complete')
        payload = done['params']['payload']
        assert payload['status'] == ('interrupted' if stop else 'complete'), payload
        assert WITHHELD in json.dumps(payload), payload
        assert_private(home, json.dumps(frames.frames))
        judges = [r for r in peer.requests if r['model'] == 'aux-judge']
        if stop:
            assert judges == []
            assert not (home / 'judges.jsonl').exists()
        else:
            assert judges, peer.requests
            sampled = [json.loads(line) for line in (home / 'judges.jsonl').read_text().splitlines()]
            assert [0, False] in sampled  # terminal refusal still judges at zero
        assert len([r for r in peer.requests if r['model'] == 'main-test']) == 1
        frames.rpc('session.close', session_id=sid)


@pytest.mark.platforms('linux')
def test_cli_ctrl_c_stop_does_not_judge(transport):
    import pty
    home, peer, env = transport
    pid, master = pty.fork()
    if pid == 0:
        os.chdir(home)
        os.execve(sys.executable, [sys.executable, '-m', 'tests.fixtures.pytest_gateway_client', 'hermes_cli.main', 'chat'], env)
    output, done = bytearray(), threading.Event()

    def read():
        while not done.is_set():
            if select.select([master], [], [], .1)[0]:
                try:
                    data = os.read(master, 65536)
                except OSError:
                    return
                if not data:
                    return
                output.extend(data)
                if b'\x1b[6n' in data:
                    os.write(master, b'\x1b[1;1R')
    reader = threading.Thread(target=read)
    reader.start()
    try:
        wait_until(lambda: b'No thanks' in output or b'\x1b[?2004h' in output,
                   timeout=60, what='CLI consent or prompt')
        if b'\x1b[?2004h' not in output:
            os.write(master, b'\r')
        wait_until(lambda: b'\x1b[?2004h' in output, timeout=60, what='CLI prompt')
        os.write(master, b'BLOCK_STARTED')
        wait_until(lambda: b'BLOCK_STARTED' in output, timeout=10, what='CLI input echo')
        # The CLI native-paste debounce starts when the receiver sees the buffer change.
        done.wait(.15)
        os.write(master, b'\r')
        assert peer.blocked.wait(60), bytes(output)
        assert (home / 'gate-registered').exists()
        os.write(master, b'\x03')
        wait_until(lambda: WITHHELD.encode() in output, timeout=60, what='stopped final refusal')
        peer.release.set()
        assert_private(home, output.decode(errors='replace'))
        assert not (home / 'judges.jsonl').exists()
        assert not any(r['model'] == 'aux-judge' for r in peer.requests)
    except AssertionError as exc:
        raise AssertionError(f'{exc}\nPTY output: {bytes(output)!r}') from exc
    finally:
        peer.release.set()
        done.set()
        os.kill(pid, signal.SIGTERM)
        os.waitpid(pid, 0)
        reader.join(10)
        os.close(master)
        assert not reader.is_alive()
