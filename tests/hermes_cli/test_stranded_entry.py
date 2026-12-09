"""Aurora read-only operational entry survives the upstream realignment."""
from __future__ import annotations

import argparse
import json
import sqlite3

import pytest


def args(*extra):
    from hermes_cli.kanban_parser import build_parser
    return build_parser(argparse.ArgumentParser().add_subparsers()).parse_args(
        ['--board', 'default', 'stranded', '--json', *extra])


def test_stranded_parser_accepts_operational_command():
    parsed = args('--limit', '1000', '--after', 't_before')
    assert parsed.limit == 1000 and parsed.after == 't_before'


def test_url_only_dispatch_reads_supplied_client_without_sqlite(monkeypatch, capsys):
    from hermes_cli import aurora_kanban_dispatch as dispatch
    from hermes_cli import aurora_kanban as ak
    monkeypatch.setattr(ak, 'is_enabled', lambda: False)
    monkeypatch.setattr(dispatch.control_plane, 'configured_url', lambda: 'http://example.test')
    monkeypatch.setattr(dispatch.control_plane, 'configured_token', lambda: None)
    monkeypatch.setattr(ak, '_env_lookup', lambda keys: None)
    monkeypatch.setattr(ak, 'control_plane_token', lambda: None)
    monkeypatch.setattr(sqlite3, 'connect', lambda *a, **kw: pytest.fail('SQLite fallback'))
    class Client:
        base_url = 'http://example.test'
        def metrics(self):
            return {'cards_by_status': {'blocked': 1}}
        def list_cards(self, **kw):
            return [{'id': 't_wait', 'status': 'blocked', 'assignee': 'default',
                     'created_at': 100, 'metadata': {}, 'blocking_question': 'Existing owner decision'}
                    ] if kw['status'] == 'blocked' else []
    assert dispatch.try_cli_dispatch('stranded', args(), client=Client()) == 0
    out = json.loads(capsys.readouterr().out)
    assert out['source'] == 'aurora' and out['census_complete']
    assert out['scanned_count'] == out['returned_count'] == 1
    assert out['known_violation_count'] == 1 and out['unknown_count'] == 1
    assert out['rows'][0]['summary']['deadline'] == 'UNKNOWN'
    assert out['read_only'] is True and out['admission_authority'] is False


@pytest.mark.parametrize('failure', ['transport', 'mismatch', 'full_page'])
def test_census_failure_is_handled_not_fallback(monkeypatch, capsys, failure):
    from hermes_cli import aurora_kanban_dispatch as dispatch
    from hermes_cli import aurora_kanban as ak
    monkeypatch.setattr(ak, 'is_enabled', lambda: True)
    monkeypatch.setattr(sqlite3, 'connect', lambda *a, **kw: pytest.fail('SQLite fallback'))
    class Client:
        def metrics(self):
            if failure == 'transport':
                raise ak.AuroraKanbanError(503, 'unavailable')
            return {'cards_by_status': {'todo': 1}}
        def list_cards(self, **kw):
            if failure == 'full_page' and kw['status'] == 'todo':
                return [{'id': f't_{i}', 'status': 'todo'} for i in range(500)]
            return []
    assert dispatch.try_cli_dispatch('stranded', args(), client=Client()) == 2
    out = capsys.readouterr()
    assert out.out == '' and 'census failed' in out.err


def test_real_entry_uses_get_only_and_keeps_global_default_lane(monkeypatch, capsys):
    from hermes_cli import aurora_kanban as ak
    from hermes_cli.kanban import kanban_command
    calls = []
    def request(self, method, path, **kw):
        assert method == 'GET', f'Unexpected mutation {method} {path}'
        calls.append((path, kw))
        if path == '/v1/metrics':
            return {'cards_by_status': {}}
        assert path == '/v1/cards'
        assert not (kw.get('params') or {}).get('lane')
        return {'cards': []}
    monkeypatch.setattr(ak, 'is_enabled', lambda: True)
    monkeypatch.setattr(ak.AuroraKanbanClient, '_request', request)
    monkeypatch.setattr(sqlite3, 'connect', lambda *a, **kw: pytest.fail('SQLite access'))
    assert kanban_command(args()) == 0
    result = json.loads(capsys.readouterr().out)
    assert result['scanned_count'] == 0 and result['census_complete']
    assert len(calls) == 9


def test_unconfigured_entry_refuses_before_local_board_init(monkeypatch, capsys):
    from hermes_cli import aurora_kanban as ak, control_plane, kanban
    monkeypatch.setattr(ak, 'is_enabled', lambda: False)
    monkeypatch.setattr(control_plane, 'configured_url', lambda: '')
    monkeypatch.setattr(kanban.kb, 'init_db', lambda: pytest.fail('created a noncanonical board'))
    monkeypatch.setattr(sqlite3, 'connect', lambda *a, **kw: pytest.fail('SQLite access'))
    assert kanban.kanban_command(args()) == 2
    assert 'local Kanban storage has been retired' in capsys.readouterr().err
