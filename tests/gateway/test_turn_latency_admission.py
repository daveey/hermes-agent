"""Optional traces survive durable admission without reaching model input."""
import pytest

from tests.gateway.test_surface_admission import _authority

IDS = {'trace_id': 'a'*32, 'root_span_id': 'b'*16}


@pytest.mark.asyncio
async def test_trace_is_bound_to_one_admission_replay_is_not_a_second_stage(tmp_path, monkeypatch):
    from gateway.session_controls import AuthorityConnection
    from hermes_cli.web_turn_stages import current, first_text, mark
    from hermes_state_runtime import list_session_admissions

    spans, seen = [], []
    class Journal:
        def emit(self, stage, **span):
            spans.append((stage, span))
    monkeypatch.setattr('hermes_cli.web_turn_stages.journal', Journal)
    async def answer(event):
        seen.append((event.text, current().wire() if current() else None))
        mark('model_admitted')
        first_text('reply')
        return 'reply'
    authority = await _authority(tmp_path, monkeypatch, answer)
    connection = AuthorityConnection(authority, object(), {'user_id': 'owner'})
    try:
        await connection.dispatch({'id': 1, 'method': 'session.resume', 'params': {'session_id': 's'}})
        params = {'session_id': 's', 'submission_id': 'trace-test', 'text': 'hello', 'latency_trace': IDS}
        first = await connection.dispatch({'id': 2, 'method': 'prompt.submit', 'params': params})
        assert first.get('result', {}).get('status') == 'queued', first
        await authority.sessions['s'].task
        replay = await connection.dispatch({'id': 3, 'method': 'prompt.submit', 'params': params})
        assert 'result' in replay, replay
        plain = await connection.dispatch({'id': 4, 'method': 'prompt.submit', 'params': {
            'session_id': 's', 'submission_id': 'plain', 'text': 'plain'}})
        assert 'result' in plain, plain
        await authority.sessions['s'].task
        malformed = await connection.dispatch({'id': 5, 'method': 'prompt.submit', 'params': {
            **params, 'submission_id': 'bad', 'latency_trace': {**IDS, 'text': 'private'}}})
        assert 'error' in malformed
    finally:
        await connection.close()
    assert seen == [('hello', IDS), ('plain', None)]
    assert [name for name, span in spans] == ['turn.hub_accepted', 'turn.model_admitted', 'turn.first_token']
    assert all(span['trace_id'] == IDS['trace_id'] and span['parent_span_id'] == IDS['root_span_id'] for _, span in spans)
    rows = list_session_admissions(authority.db, session_id='s', pending_only=False)
    assert len(rows) == 2
    assert next(row for row in rows if row['request_id'] == 'trace-test')['payload']['latency_trace'] == IDS
    assert current() is None


@pytest.mark.asyncio
@pytest.mark.parametrize('first_trace,retry_trace', [
    ({'latency_trace': None}, {}),
    ({}, {'latency_trace': None}),
    ({'latency_trace': None}, {'latency_trace': None}),
])
async def test_null_trace_is_omitted_and_exact_retry_is_same_admission(
    tmp_path, monkeypatch, first_trace, retry_trace,
):
    from gateway.session_controls import AuthorityConnection
    from hermes_cli.web_turn_stages import current
    from hermes_state_runtime import list_session_admissions

    seen = []
    async def answer(event):
        seen.append((event.text, current()))
        return 'reply'

    authority = await _authority(tmp_path, monkeypatch, answer)
    connection = AuthorityConnection(authority, object(), {'user_id': 'owner'})
    params = {'session_id': 's', 'submission_id': 'nullable-trace', 'text': 'hello'}
    try:
        await connection.dispatch({'id': 1, 'method': 'session.resume', 'params': {'session_id': 's'}})
        first = await connection.dispatch({'id': 2, 'method': 'prompt.submit', 'params': {**params, **first_trace}})
        assert first.get('result', {}).get('status') == 'queued', first
        await authority.sessions['s'].task
        retry = await connection.dispatch({'id': 3, 'method': 'prompt.submit', 'params': {**params, **retry_trace}})
        assert retry.get('result', {}).get('admission_id') == first['result']['admission_id'], retry
    finally:
        await connection.close()
    assert seen == [('hello', None)]
    rows = list_session_admissions(authority.db, session_id='s', pending_only=False)
    assert len(rows) == 1
    assert 'latency_trace' not in rows[0]['payload']
