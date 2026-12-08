"""Retry pre-publication CP failures, never replay an uncertain transcript write."""
import json
from types import SimpleNamespace

import pytest

from agent import session_persistence as persistence
from persistence.core.errors import StoreUnavailable, TransientStoreError
from tests.agent.test_load_time_durability_stamp import _make_flush_agent
from tests.persistence.aurora import test_transcript_replace_physical as helpers

cp = helpers.cp
loopback_only = helpers.loopback_only


def _agent(cp):
    return _make_flush_agent(SimpleNamespace(read_only=False, messages=cp.repo), 'root')


def _messages():
    return [
        {'role': 'assistant', 'content': '', 'tool_calls': [
            {'id': 'call', 'type': 'function', 'function': {'name': 'example', 'arguments': '{}'}}]},
        {'role': 'tool', 'content': 'actual tool result', 'tool_call_id': 'call'},
    ]


def _waits(monkeypatch, messages, then=lambda: None):
    waits = []

    def wait(delay):
        assert not any(m.get(persistence._DB_PERSISTED_MARKER) for m in messages)
        waits.append(delay)
        then()

    monkeypatch.setattr(persistence, 'time', SimpleNamespace(sleep=wait), raising=False)
    return waits


@pytest.mark.parametrize('reason', ['storage_unavailable', 'revision_conflict'])
def test_flush_retries_read_refusal_and_stamps_only_the_committed_batch(cp, monkeypatch, reason):
    agent, messages = _agent(cp), _messages()
    cp.read_reply = 409, {'detail': {'reason': reason}}
    waits = _waits(monkeypatch, messages, lambda: setattr(cp, 'read_reply', None))
    assert agent._flush_messages_to_session_db(messages) is True
    assert len(waits) == 1 and .125 <= waits[0] <= .25
    assert cp.commits == 1 and cp.sequence == 21
    assert all(m[persistence._DB_PERSISTED_MARKER] for m in messages)
    assert cp.messages[-1]['tool_call_uid'] == json.loads(cp.messages[-2]['tool_call_uids'])['call']
    assert cp.messages[-1]['content'] == 'actual tool result'
    assert agent._flush_messages_to_session_db(messages) is True
    assert cp.commits == 1


@pytest.mark.parametrize('phase', ['observation', 'read'])
@pytest.mark.parametrize('error', [StoreUnavailable, TransientStoreError, TimeoutError])
def test_flush_retries_timeout_only_before_any_publication(cp, monkeypatch, phase, error):
    agent, messages = _agent(cp), _messages()
    request, failures = cp.ctx.transport.request, []
    target = 'runtime/latest' if phase == 'observation' else 'transcript/edit/read'

    def flaky(method, path, **kwargs):
        if path.endswith(target) and not failures:
            failures.append(path)
            raise error('temporary read failure')
        return request(method, path, **kwargs)

    monkeypatch.setattr(cp.ctx.transport, 'request', flaky)
    waits = _waits(monkeypatch, messages)
    assert agent._flush_messages_to_session_db(messages) is True
    assert failures and len(waits) == 1 and cp.commits == 1


def test_flush_exhaustion_is_bounded_and_keeps_live_tool_results_unstamped(cp, monkeypatch):
    agent, messages = _agent(cp), _messages()
    cp.read_reply = 409, {'detail': {'reason': 'storage_unavailable'}}
    waits = _waits(monkeypatch, messages)
    assert agent._flush_messages_to_session_db(messages) is False
    assert len(waits) == 3
    assert all(ceiling / 2 <= delay <= ceiling for delay, ceiling in zip(waits, [.25, .5, 1.]))
    assert cp.commits == 0 and cp.sequence == 19
    assert len([p for p, _ in cp.requests if p.endswith('transcript/edit/read')]) == 4
    assert messages[-1]['content'] == 'actual tool result'
    assert not any(m.get(persistence._DB_PERSISTED_MARKER) for m in messages)


@pytest.mark.parametrize('reason', ['owner_mismatch', 'stale_epoch', 'permission_denied'])
def test_flush_never_retries_nontransient_authority_refusals(cp, monkeypatch, reason):
    agent, messages = _agent(cp), _messages()
    cp.read_reply = 409, {'detail': {'reason': reason}}
    waits = _waits(monkeypatch, messages)
    assert agent._flush_messages_to_session_db(messages) is False
    assert not waits and cp.commits == 0


@pytest.mark.parametrize('reply', [(0, {}), (500, {}), (200, b'bad'),
                                 (409, {'detail': {'reason': 'storage_unavailable'}})])
def test_flush_never_replays_lost_or_untrusted_publication_ack(cp, monkeypatch, reply):
    agent, messages = _agent(cp), _messages()
    cp.reply = reply
    waits = _waits(monkeypatch, messages)
    assert agent._flush_messages_to_session_db(messages) is False
    assert cp.commits == 1 and not waits
    assert len([p for p, _ in cp.requests if p.endswith('transcript/edit/read')]) == 1
    assert len([p for p, _ in cp.requests if p.endswith('transcript/edit/replace')]) == 1
    assert not any(m.get(persistence._DB_PERSISTED_MARKER) for m in messages)


def test_flush_retries_exhausted_proven_cas_conflict(cp, monkeypatch):
    from persistence.aurora.coordination_cp import transaction
    monkeypatch.setattr(transaction.time, 'sleep', lambda delay: None)
    cp.conflicts = transaction.CONFLICT_ATTEMPTS
    agent, messages = _agent(cp), _messages()
    waits = _waits(monkeypatch, messages)
    assert agent._flush_messages_to_session_db(messages) is True
    assert len(waits) == 1 and cp.commits == 1


def test_acknowledged_batch_prefix_is_not_replayed(cp, monkeypatch):
    from persistence.conversation.messages import batch_progress
    agent, messages = _agent(cp), _messages()
    append = cp.repo.append_batch
    request = cp.ctx.transport.request

    def unavailable_after_prefix(method, path, **kwargs):
        if cp.commits == 1 and path.endswith('transcript/edit/read'):
            raise TimeoutError('next chunk read timed out')
        return request(method, path, **kwargs)

    monkeypatch.setattr(cp.ctx.transport, 'request', unavailable_after_prefix)
    errors = []

    def chunked(sid, items, **kwargs):
        try:
            return append(sid, items, chunk_rows=1, **kwargs)
        except TimeoutError as exc:
            errors.append(exc)
            raise

    monkeypatch.setattr(cp.repo, 'append_batch', chunked)
    waits = _waits(monkeypatch, messages)
    assert agent._flush_messages_to_session_db(messages) is False
    assert len(errors) == 1
    progress = batch_progress(errors[0])
    assert progress is not None and len(progress.outcomes) == 1
    assert cp.commits == 1 and not waits
