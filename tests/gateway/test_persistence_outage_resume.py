"""Kill/restore the owned CP transport mid-tool; a real agent and FIFO continue once.

The loopback CP implements the transport/health wire. Durable admissions/transcript
use an isolated SQLite backend, so the test needs neither AWS nor a production CP.
"""
import asyncio
from pathlib import Path
import subprocess
import sys
from unittest.mock import patch

import pytest

from gateway.config import GatewayConfig
from gateway.run import GatewayRunner
from gateway.session_authority import initialize_session_authority
from gateway.session_contract import SessionActor, Submission
from gateway.session_local import create_local_session
from gateway.session_results import execution_result
from persistence import ProfileScope
from persistence.aurora._backend import AuroraStorageHealth
from persistence.aurora._transport import AuroraTransport
from tests.agent.test_tool_call_incremental_persistence import (
    _make_agent, _attach_real_session_db, _mock_tool_call, _mock_response,
)
from tests.fixtures.child_env import hermes_child_env
from tests.waiting import async_wait_until


def _cp(port=0):
    child = subprocess.Popen(
        [sys.executable, str(Path(__file__).parent / 'fixtures/persistence_outage_cp.py'), str(port)],
        stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        text=True, env=hermes_child_env(('PATH', 'LANG', 'TZ')))
    line = child.stdout.readline()
    if not line:
        out, err = child.communicate(timeout=5)
        raise AssertionError((child.returncode, out, err))
    return child, int(line)


@pytest.fixture
def cp_processes():
    children = []
    def start(port=0):
        child, bound = _cp(port)
        children.append(child)
        return child, bound
    yield start
    for child in children:
        if child.poll() is None:
            child.kill()
        child.communicate(timeout=5)


@pytest.mark.asyncio
@pytest.mark.parametrize('ending', ['resume', 'remote_writes', 'cleanup_error', 'stop', 'superseded', 'retry_fails'])
async def test_kill_cp_mid_tool_then_restore_resumes_exactly_once(tmp_path, monkeypatch, cp_processes, ending):
    from agent.tool_dispatch_helpers import make_tool_result_message
    from agent.tool_executor import _flush_session_db_after_tool_progress
    monkeypatch.setenv('HERMES_HOME', str(tmp_path))
    monkeypatch.setattr('agent.title_generator.maybe_auto_title', lambda *a, **k: None)
    runner = GatewayRunner(GatewayConfig(sessions_dir=tmp_path / 'sessions'))
    authority = await initialize_session_authority(runner, profile_id='default', instance_id='owner')
    actor = SessionActor('human', 'default', frozenset({'session:create', 'session:submit', 'session:read', 'session:control'}), 'desktop')
    ref = create_local_session(authority, actor, dict(request_id='chat', source='gui', model='fixture', toolsets=[]))
    live = authority.sessions[ref.session_id]
    await authority.attach(actor, ref)
    child, port = cp_processes()
    transport = AuroraTransport(base_url=f'http://127.0.0.1:{port}', timeout=0.2)
    health = AuroraStorageHealth(ProfileScope(tmp_path, 'default'), transport)
    monkeypatch.setattr(authority.persistence, 'health', health)
    # Compose remote write availability with real durable custody: marker, terminal
    # result and continuation commits cannot slip through the killed transport.
    # This is a transport-gated SQLite adapter, NOT a deployed Aurora/Postgres CP.
    persisted = []

    def gated(fn, path):
        def commit(*args, **kwargs):
            transport.request('POST', path, body={})
            result = fn(*args, **kwargs)
            persisted.append(path)
            return result
        return commit

    if ending == 'remote_writes':
        monkeypatch.setattr(runner.session_store, '_save', gated(runner.session_store._save, '/route'))
        for name in ('settle', 'admit'):
            repository = authority.persistence.admissions
            monkeypatch.setattr(repository, name, gated(getattr(repository, name), '/' + name))
    # Warm a positive probe: recovery must not accept it after the listener dies.
    assert health.probe().status == 'ok'
    agent = _make_agent()
    db = _attach_real_session_db(agent, tmp_path / 'state.db', ref.session_id)
    original_flush = agent._flush_messages_to_session_db
    def flush(messages, conversation_history=None):
        transport.request('POST', '/append', body={})
        return original_flush(messages, conversation_history)
    agent._flush_messages_to_session_db = flush
    agent.client.chat.completions.create.side_effect = [
        _mock_response(content='', finish_reason='tool_calls', tool_calls=[_mock_tool_call()]),
        _mock_response(content='finished after outage', finish_reason='stop'),
    ]
    calls, results, frames = [], [], []
    live.event_stream.observers.add(frames.append)
    def tool(assistant, messages, task_id, api_call_count=0):
        calls.append('effect')
        (tmp_path / 'effect.txt').write_text('written once')
        child.kill()
        child.wait(timeout=5)
        messages.append(make_tool_result_message('web_search', 'written once', 'call_1'))
        _flush_session_db_after_tool_progress(agent, messages, stage='test tool')
    async def answer(event):
        calls.append('turn')
        if ending == 'retry_fails' and len(results) == 1:
            result = {k: v for k, v in results[0].items() if k not in {'interrupted', 'resume_pending'}}
            results.append(result)
            execution_result.get()['result'] = result
            return ''
        with patch.object(agent, '_execute_tool_calls', side_effect=tool):
            result = await asyncio.to_thread(agent.run_conversation, event.text)
        results.append(result)
        execution_result.get()['result'] = result
        if ending == 'cleanup_error' and len(results) == 1:
            from persistence.core.errors import StoreUnavailable
            raise StoreUnavailable('cleanup failed after the known turn failure')
        return result.get('final_response') or ''
    monkeypatch.setattr(runner, '_handle_message', answer)
    try:
        receipt = await authority.submit(actor, Submission('human-turn', ref, {'text': 'write the file'}, 'queue'))
        await async_wait_until(lambda: live.resume_pending, timeout=15, what='pending persistence recovery')
        assert results[0]['failure_reason'] == 'session_persistence_failed:unreachable'
        assert not authority.sessions[ref.session_id].task.done()
        assert calls == ['turn', 'effect']
        assert health.probe(fresh=True).status == 'degraded'
        assert any(f['params']['type'] == 'session.info' and
                   f['params']['payload'].get('resume_pending') is True for f in frames)
        if ending == 'stop':
            generation = authority.persistence.admissions.get(admission_id=receipt.admission_id).generation
            await authority.interrupt(actor, ref, generation)
        if ending == 'superseded':
            await authority.submit(actor, Submission('newer-human', ref, {'text': 'do something else'}, 'queue'))
        child, _ = cp_processes(port)
        await asyncio.wait_for(live.task, 25)
        rows = authority.persistence.admissions.list(session_id=ref.session_id, pending_only=False)
        expected = 1 if ending == 'stop' else 2
        assert len(rows) == expected
        assert rows[0].admission_id == receipt.admission_id and rows[0].outcome == 'interrupted'
        if ending != 'stop':
            assert rows[1].outcome == ('failed' if ending == 'retry_fails' else 'completed')
            assert calls == ['turn', 'effect', 'turn']
            if ending != 'retry_fails':
                assert results[1]['final_response'] == 'finished after outage'
        else:
            assert calls == ['turn', 'effect']
        assert not live.resume_pending
        assert not runner.session_store._entries[live.route].resume_pending
        if ending == 'remote_writes':
            assert persisted.count('/admit') == 2
            assert persisted.count('/settle') == 2
            assert persisted.index('/route') < persisted.index('/settle')
        # Repeated scheduling/health success cannot create a third continuation.
        authority._schedule(ref)
        await asyncio.wait_for(live.task, 5)
        assert len(authority.persistence.admissions.list(session_id=ref.session_id, pending_only=False)) == expected
        if ending in {'resume', 'retry_fails', 'superseded'}:
            # Crash after admission ACK but before marker clear: replay the durable marker.
            from gateway.session_persistence_recovery import restore_resume
            await runner.async_session_store.mark_resume_pending(
                live.route, reason='persistence_unreachable:' + receipt.admission_id)
            await restore_resume(authority, ref)
            await restore_resume(authority, ref)
            await asyncio.wait_for(live.task, 5)
            assert len(authority.persistence.admissions.list(session_id=ref.session_id, pending_only=False)) == expected
            assert calls == ['turn', 'effect', 'turn']
    finally:
        child.kill() if child.poll() is None else None
        child.communicate(timeout=5)
        db.close()
        runner.session_store.close_all_db_handles()


@pytest.mark.asyncio
@pytest.mark.parametrize('cause', ['disk', 'corrupt', 'locked', 'unknown'])
async def test_non_network_turn_failure_does_not_probe_or_resume(tmp_path, monkeypatch, cause):
    monkeypatch.setenv('HERMES_HOME', str(tmp_path))
    runner = GatewayRunner(GatewayConfig(sessions_dir=tmp_path / 'sessions'))
    authority = await initialize_session_authority(runner, profile_id='default', instance_id='owner')
    actor = SessionActor('human', 'default', frozenset({'session:create', 'session:submit', 'session:read'}), 'desktop')
    ref = create_local_session(authority, actor, dict(request_id='chat', source='gui', model='fixture', toolsets=[]))
    await authority.attach(actor, ref)
    def forbidden_probe(**kwargs):
        pytest.fail('a disk/corrupt/locked/unknown turn must not probe for auto-resume')
    monkeypatch.setattr(authority.persistence.health, 'probe', forbidden_probe)
    async def failed(owner, ref, row):
        owner.pending_results[row['admission_id']] = {
            'result': {'failure_reason': 'session_persistence_failed:' + cause,
                       'failed': True, 'error': 'storage failure'}, 'usage': {}}
        return ''
    monkeypatch.setattr('gateway.session_finite.execute_finite_admission', failed)
    try:
        await authority.submit(actor, Submission('human', ref, {'text': 'work'}, 'queue'))
        await asyncio.wait_for(authority.sessions[ref.session_id].task, 5)
        rows = authority.persistence.admissions.list(session_id=ref.session_id, pending_only=False)
        assert len(rows) == 1 and rows[0].outcome == 'failed'
        assert not authority.sessions[ref.session_id].resume_pending
    finally:
        runner.session_store.close_all_db_handles()
