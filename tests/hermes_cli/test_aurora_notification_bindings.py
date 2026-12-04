"""Aurora CLI signing, exact acknowledgement and current-chat fences."""
import base64
import hashlib
import hmac
import json
from types import SimpleNamespace

import pytest

from hermes_cli.aurora_notifications import client as producer

KEY = dict(key_id='key-a', gateway='gateway-a', profile='default', secret='x' * 40)


class Client:
    def __init__(self):
        self.calls = []

    def _request(self, method, path, *, body, notification_credential):
        self.calls.append((method, path, body, notification_credential))
        return {'ok': True, 'binding': {**body, 'released': path.endswith('/release'),
                                      'evidence_source': 'authenticated_gateway_v1'}}


@pytest.fixture
def key(monkeypatch):
    monkeypatch.setattr(producer, 'get_secret_str', lambda name: json.dumps(KEY))


def test_notification_credential_survives_request_transport(key, monkeypatch):
    from hermes_cli.aurora_kanban import AuroraKanbanClient

    client = AuroraKanbanClient(base_url='https://cp.example', api_token='fixture-token')
    calls = []

    def raw(method, path, *, body, extra_headers, **kwargs):
        calls.append((method, path, extra_headers))
        return {'ok': True, 'binding': {**body, 'released': False,
                                       'evidence_source': 'authenticated_gateway_v1'}}

    monkeypatch.setattr(client, '_raw_request', raw)
    producer.produce(client, action='subscribe', session_id='session-a', profile='default', card_id='card-a')
    assert calls[0][0:2] == ('POST', '/v1/cards/card-a/notification-bindings/subscribe')
    assert calls[0][2]['X-Hermes-Notification-Credential'].startswith('v1.key-a.')


def test_signed_identity_and_replay_generation(key):
    client = Client()
    kwargs = dict(session_id='session-a', profile='default', card_id='card-a', kind='notify+wake')
    first = producer.produce(client, action='subscribe', **kwargs)
    second = producer.produce(client, action='subscribe', **kwargs)
    assert first == second
    released = producer.produce(client, action='release', **kwargs)
    assert released['binding']['binding_id'] == first['binding']['binding_id']
    assert released['binding']['released'] is True
    method, path, body, token = client.calls[0]
    assert method == 'POST' and path == '/v1/cards/card-a/notification-bindings/subscribe'
    version, kid, payload, signature = token.split('.')
    assert (version, kid) == ('v1', 'key-a')
    assert hmac.compare_digest(signature, hmac.new(KEY['secret'].encode(),
        f'{version}.{kid}.{payload}'.encode(), hashlib.sha256).hexdigest())
    claims = json.loads(base64.urlsafe_b64decode(payload + '=' * (-len(payload) % 4)))
    assert claims == {**body, 'action': 'subscribe'}


def test_missing_foreign_key_and_bad_ack_fail_closed(monkeypatch, key):
    client = Client()
    with pytest.raises(ValueError, match='scope mismatch'):
        producer.produce(client, action='subscribe', session_id='s', profile='other', card_id='c')
    monkeypatch.setattr(producer, 'get_secret_str', lambda name: '')
    with pytest.raises(ValueError, match='credential missing'):
        producer.produce(client, action='subscribe', session_id='s', profile='default', card_id='c')
    assert client.calls == []
    monkeypatch.setattr(producer, 'get_secret_str', lambda name: json.dumps(KEY))
    monkeypatch.setattr(client, '_request', lambda *a, **k: {'ok': True, 'binding': {}})
    with pytest.raises(ValueError, match='acknowledgement mismatch'):
        producer.produce(client, action='subscribe', session_id='s', profile='default', card_id='c')


def test_cli_dispatch_subscribe_and_unsubscribe(key, monkeypatch, capsys):
    from hermes_cli import aurora_kanban, aurora_kanban_dispatch as dispatch
    from hermes_cli.aurora_notifications import command

    monkeypatch.setattr(aurora_kanban, 'is_enabled', lambda: True)
    monkeypatch.setattr(command, 'get_session_env', lambda name: {
        'HERMES_SESSION_ID':'session-a', 'HERMES_SESSION_PLATFORM':'telegram',
        'HERMES_SESSION_CHAT_ID':'chat-a'}.get(name))
    monkeypatch.setattr(command, 'get_active_profile_name', lambda: 'default')
    client = Client()
    args = SimpleNamespace(task_id='card-a', platform='telegram', chat_id='chat-a',
                           thread_id=None, json=True, delivery_mode='notify+wake')
    for action in ('notify-subscribe','notify-unsubscribe'):
        args.kanban_action = action
        assert dispatch.try_cli_dispatch(action, args, client=client) == 0
        result = json.loads(capsys.readouterr().out)
        assert result['binding']['released'] is (action == 'notify-unsubscribe')
    args.chat_id = 'foreign'
    assert dispatch.try_cli_dispatch('notify-subscribe', args, client=client) == 1
    assert 'differs from current session' in capsys.readouterr().err
    assert len(client.calls) == 2
    args.chat_id = 'chat-a'
    args.session_id = 'foreign-sid'
    assert dispatch.try_cli_dispatch('notify-subscribe', args, client=client) == 1
    assert 'SID differs' in capsys.readouterr().err
    assert len(client.calls) == 2
