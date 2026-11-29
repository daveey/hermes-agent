"""Legacy Desktop submits own their observation context on the real worker thread."""
import json
import threading

import pytest

from hermes_cli import web_turn_stages as stages
from hermes_cli.web_request_stages import StageJournal
from tests.tui_gateway.test_tui_gateway_server import _session
from tui_gateway import server

IDS = {'trace_id': 'a' * 32, 'root_span_id': 'b' * 16}


class Agent:
    model = 'fixture'
    provider = 'fixture'
    session_id = 'session-key'
    context_compressor = None

    def clear_interrupt(self):
        pass

    def run_conversation(self, prompt, conversation_history=None, stream_callback=None, **kwargs):
        self.trace = stages.current()
        stages.mark('model_admitted')
        stream_callback(None)
        stream_callback('  ')
        if self.trace is not None:
            assert 'first_token' not in self.trace.seen
        # A provider callback need not inherit the worker's ContextVars.
        callback = threading.Thread(target=stream_callback, args=('hello',))
        callback.start()
        callback.join(10)
        assert not callback.is_alive()
        stream_callback(' world')
        return {'final_response': 'hello world', 'messages': [
            {'role': 'user', 'content': prompt}, {'role': 'assistant', 'content': 'hello world'}]}


@pytest.mark.parametrize('traced', [True, False])
def test_legacy_submit_journal_and_delta_on_worker(monkeypatch, tmp_path, traced, no_background_link_refresh):
    path = tmp_path / 'request-stages.jsonl'
    journal = StageJournal(path)
    monkeypatch.setattr(stages, 'journal', lambda: journal)
    frames, workers = [], []
    monkeypatch.setattr(server, '_emit', lambda event, sid, payload=None: frames.append((event, payload)))
    monkeypatch.setattr(server, '_ensure_session_db_row', lambda session: None)
    monkeypatch.setattr(server, '_persist_branch_seed', lambda session: None)
    monkeypatch.setattr(server, '_session_info', lambda *args: {})
    monkeypatch.setattr(server, 'make_stream_renderer', lambda cols: None)
    monkeypatch.setattr(server, 'render_message', lambda *args: None)
    monkeypatch.setattr(server, '_load_cfg', lambda: {'dashboard': {'turn_isolation': False}})

    def start(target, **kwargs):
        # Real thread, deliberately without copy_context: the worker must establish its own scope.
        worker = threading.Thread(target=target)
        workers.append(worker)
        worker.start()

    monkeypatch.setattr(server, '_start_session_work', start)
    agent = Agent()
    session = _session(agent=agent)
    server._sessions['latency-test'] = session
    params = {'session_id': 'latency-test', 'text': 'hello'}
    if traced:
        params['latency_trace'] = IDS
    try:
        reply = server.handle_request({'id': 'p', 'method': 'prompt.submit', 'params': params})
        assert reply.get('result', {}).get('status') == 'streaming', reply
        for worker in workers:
            worker.join(30)
            assert not worker.is_alive()
        for worker in threading.enumerate():
            if worker.name == 'prompt-turn-latency-test':
                workers.append(worker)
                worker.join(30)
                assert not worker.is_alive()
        assert stages.current() is None
    finally:
        for worker in workers:
            worker.join(30)
        server._sessions.pop('latency-test', None)
        journal.stopped.set()
        journal.thread.join(5)
    rows = [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []
    turns = [row for row in rows if row['stage'].startswith('turn.')]
    deltas = [payload for event, payload in frames if event == 'message.delta']
    assert [payload['text'] for payload in deltas] == [None, '  ', 'hello', ' world'], frames
    if traced:
        assert [row['stage'] for row in turns] == [
            'turn.hub_accepted', 'turn.model_admitted', 'turn.first_token']
        assert {row['trace_id'] for row in turns} == {IDS['trace_id']}
        assert all(row['attrs'] == {'session': 'session-key', 'profile': 'default'} for row in turns)
        assert all(payload['latency_trace'] == IDS for payload in deltas)
        assert agent.trace.closed
    else:
        assert turns == []
        assert all('latency_trace' not in payload for payload in deltas)


def test_invalid_trace_refused_before_session_lookup():
    reply = server.handle_request({'id': 'p', 'method': 'prompt.submit', 'params': {
        'session_id': 'absent', 'text': 'hello', 'latency_trace': {**IDS, 'trace_id': '0' * 32}}})
    assert 'error' in reply
    assert 'invalid latency trace' in reply['error']['message']


def test_legacy_capability_advertises_turn_latency():
    reply = server.handle_request({'id': 'c', 'method': 'client.capabilities', 'params': {}})
    assert reply['result']['turn_latency'] is True
