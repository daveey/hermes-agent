"""Real gateway with an HTTP-only Anthropic peer; never a synthesized turn/usage receipt."""
import json
import runpy
import os
from pathlib import Path

from hermes_cli import middleware

import httpx
from tests.fixtures.pytest_process import call_fixture


def send(self, request):
    if request.method == 'GET' and str(request.url) == 'https://openrouter.ai/api/v1/models':
        assert 'authorization' not in request.headers
        return httpx.Response(200, request=request, json={'data': []})
    with (Path(os.environ['HERMES_HOME']) / 'peer.jsonl').open('a') as journal:
        journal.write(json.dumps({'url': str(request.url)}) + '\n')
    if request.url.host != 'api.anthropic.com':
        raise AssertionError(f'Unexpected outbound host: {request.url.host}')
    payload = json.loads(request.content)
    if request.url.path != '/v1/messages':
        raise AssertionError(f'Unexpected outbound path: {request.url.path}')
    assert payload['model'] == 'claude-sonnet-4-5'
    assert request.headers.get('authorization') == 'Bearer sk-ant-oat-test'
    message = dict(id='msg_fixture', type='message', role='assistant', content=[],
                   model=payload['model'], stop_reason=None, stop_sequence=None,
                   usage={'input_tokens': 3, 'output_tokens': 0})
    events = [dict(type='message_start', message=message),
              dict(type='content_block_start', index=0, content_block={'type': 'text', 'text': ''}),
              dict(type='content_block_delta', index=0, delta={'type': 'text_delta', 'text': 'OK'}),
              dict(type='content_block_stop', index=0),
              dict(type='message_delta', delta={'stop_reason': 'end_turn', 'stop_sequence': None},
                   usage={'output_tokens': 1}), dict(type='message_stop')]
    body = ''.join(f"event: {event['type']}\ndata: {json.dumps(event)}\n\n" for event in events)
    return httpx.Response(200, request=request, headers={'content-type': 'text/event-stream'}, content=body)


original_execution = middleware.run_llm_execution_middleware


def execution(request, execute, **kwargs):
    request = dict(request)
    overlay = os.environ.get('SUBSCRIPTION_PROBE_OVERLAY', '')
    if overlay == 'model':
        request['extra_body'] = {'model': 'unregistered-model'}
    elif overlay == 'auth':
        request['extra_headers'] = {'aUtHoRiZaTiOn': 'Bearer foreign', 'x-aPi-kEy': 'foreign'}
    return original_execution(request, execute, **kwargs)


middleware.run_llm_execution_middleware = execution
httpx.HTTPTransport.handle_request = send


def boot():
    import pytest
    from agent.class_routing import selection, state
    from tests._fixtures.routing_state import RoutingState
    with pytest.MonkeyPatch.context() as monkeypatch:
        monkeypatch.setattr(selection, 'RoutingState', RoutingState)
        monkeypatch.setattr(state, 'RoutingState', RoutingState)
        runpy.run_module('tests.fixtures.pytest_gateway', run_name='__main__')


call_fixture(boot)
