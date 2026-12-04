"""Public parser/dispatch regression coverage for SID-first notifications."""
import argparse
import json

import pytest

from hermes_cli import aurora_kanban, aurora_kanban_dispatch, kanban_parser
from hermes_cli.aurora_notifications import client as producer, command
from tests.hermes_cli.test_aurora_notification_bindings import KEY, Client
from hermes_cli import control_plane


@pytest.mark.parametrize('action', ['notify-subscribe', 'notify-unsubscribe'])
@pytest.mark.parametrize('enabled,url', [(True, ''), (False, 'https://cp.example'), (True, 'https://cp.example')])
def test_parser_matches_dispatch_activation(monkeypatch, capsys, action, enabled, url):
    monkeypatch.setattr(aurora_kanban, 'is_enabled', lambda: enabled)
    monkeypatch.setattr(control_plane, 'configured_url', lambda: url)
    monkeypatch.setattr(command, 'get_session_env', lambda name: None)
    monkeypatch.setattr(command, 'get_active_profile_name', lambda: 'default')
    monkeypatch.setattr(producer, 'get_secret_str', lambda name: json.dumps(KEY))
    args = parse([action, 'card-a', '--session-id', 'session-a', '--json'])
    client = Client()
    assert aurora_kanban_dispatch.try_cli_dispatch(action, args, client=client) == 0
    assert json.loads(capsys.readouterr().out)['binding']['session_id'] == 'session-a'
    assert len(client.calls) == 1


def parse(argv):
    parser = argparse.ArgumentParser()
    kanban_parser.build_parser(parser.add_subparsers(dest='command'))
    return parser.parse_args(['kanban', *argv])


@pytest.mark.parametrize('action', ['notify-subscribe', 'notify-unsubscribe'])
@pytest.mark.parametrize('ambient', [False, True])
def test_sid_first_public_parser_dispatch(monkeypatch, capsys, action, ambient):
    monkeypatch.setattr(aurora_kanban, 'is_enabled', lambda: True)
    context = {'HERMES_SESSION_ID': 'session-a', 'HERMES_SESSION_PLATFORM': 'telegram',
               'HERMES_SESSION_CHAT_ID': 'chat-a', 'HERMES_SESSION_THREAD_ID': 'thread-a'} if ambient else {}
    monkeypatch.setattr(command, 'get_session_env', context.get)
    monkeypatch.setattr(command, 'get_active_profile_name', lambda: 'default')
    monkeypatch.setattr(producer, 'get_secret_str', lambda name: json.dumps(KEY))
    args = parse([action, 'card-a', '--json', *([] if ambient else ['--session-id', 'session-a'])])
    client = Client()
    assert aurora_kanban_dispatch.try_cli_dispatch(action, args, client=client) == 0
    assert json.loads(capsys.readouterr().out)['binding']['session_id'] == 'session-a'
    assert len(client.calls) == 1


@pytest.mark.parametrize('flag', ['--platform', '--chat-id', '--thread-id', '--session-id'])
def test_supplied_conflicting_target_rejected(monkeypatch, capsys, flag):
    monkeypatch.setattr(aurora_kanban, 'is_enabled', lambda: True)
    context = {'HERMES_SESSION_ID': 'session-a', 'HERMES_SESSION_PLATFORM': 'telegram',
               'HERMES_SESSION_CHAT_ID': 'chat-a', 'HERMES_SESSION_THREAD_ID': 'thread-a'}
    monkeypatch.setattr(command, 'get_session_env', context.get)
    args = parse(['notify-subscribe', 'card-a', flag, 'foreign', '--json'])
    client = Client()
    assert aurora_kanban_dispatch.try_cli_dispatch(args.kanban_action, args, client=client) == 1
    assert 'differs from current session' in capsys.readouterr().err
    assert client.calls == []


@pytest.mark.parametrize('action', ['notify-subscribe', 'notify-unsubscribe'])
def test_sqlite_still_requires_legacy_address(monkeypatch, action):
    monkeypatch.setattr(aurora_kanban, 'is_enabled', lambda: False)
    monkeypatch.setattr(control_plane, 'configured_url', lambda: '')
    with pytest.raises(SystemExit) as error:
        parse([action, 'card-a', '--session-id', 'session-a'])
    assert error.value.code == 2
    assert parse([action, 'card-a', '--platform', 'telegram', '--chat-id', 'chat-a']).chat_id == 'chat-a'


def test_dotted_key_rejected_before_transport(monkeypatch):
    monkeypatch.setattr(producer, 'get_secret_str', lambda name: json.dumps({**KEY, 'key_id': 'gateway.prod'}))
    client = Client()
    with pytest.raises(ValueError, match='key ID'):
        producer.produce(client, action='subscribe', profile='default', session_id='session-a', card_id='card-a')
    assert client.calls == []
