"""Exact-head review probes; disposable client, no live writes."""
import argparse
import json
import pytest
from tests.hermes_cli import test_kanban_actionability_aurora_record as h

env = h.env


def cli(operation, path):
    from hermes_cli.kanban import kanban_command
    return kanban_command(argparse.Namespace(kanban_action='record-actionability',
        operation=operation, request_file=str(path), board=None))


def prepare(env, tmp_path, capsys, applied, blocked_at='2026-11-30T01:00:00.100000+00:00'):
    from hermes_cli import kanban_cli_native
    env.setattr(kanban_cli_native, 'offered', lambda args: None)
    c = h.Client([h.card('t_1', 'blocked', blocked_at=blocked_at,
                        blocking_question='Original decision')])
    env.setattr(h.aurora, 'client_if_enabled', lambda: c)
    env.setattr(h.record.time, 'time', lambda: h.NOW)
    path = tmp_path / 'request.json'
    path.write_text(json.dumps({'task_id': 't_1', **h.obligation()}))
    assert cli('preview', path) == 0
    value = json.loads(capsys.readouterr().out)
    path.write_text(json.dumps({k: value[k] for k in ('op_id', 'request_sha256')}))
    if applied:
        assert cli('apply', path) == 0
        capsys.readouterr()
    return c, path


def change(c, kind):
    card = c.cards['t_1']
    if kind == 'repark':
        # CP update_card sets a new full-precision blocked_at on every blocked PATCH,
        # preserves contract metadata, and increments version on every PATCH.
        card.update(status='ready', blocked_at=None, version=card['version'] + 1)
        card.update(status='blocked', blocked_at='2026-11-30T01:00:00.900000+00:00',
                    blocking_question='Successor decision', version=card['version'] + 1)
    else:
        # CP permits this PATCH without a status field and preserves blocked_at.
        card.update(blocking_question='Different decision', version=card['version'] + 1)


@pytest.mark.parametrize('kind', ['repark', 'question'])
def test_stale_blocked_preview_refused(env, tmp_path, capsys, kind):
    c, path = prepare(env, tmp_path, capsys, False)
    change(c, kind)
    assert cli('apply', path) != 0, 'old preview was applied to changed blocked source'
    assert not c.patches


@pytest.mark.parametrize('kind', ['repark', 'question'])
def test_stale_blocked_contract_not_in_census(env, tmp_path, capsys, kind):
    c, _path = prepare(env, tmp_path, capsys, True)
    change(c, kind)
    row = h.aurora.report(c, now=h.NOW)['rows'][0]
    assert not any('#actionability_contract=' in ref for ref in row['source_refs']), row


@pytest.mark.parametrize('kind', ['repark', 'question'])
def test_stale_blocked_escalation_refused(env, tmp_path, capsys, kind):
    c, path = prepare(env, tmp_path, capsys, True)
    change(c, kind)
    env.setattr(h.record.time, 'time', lambda: h.NOW + 3600)
    assert cli('escalate', path) != 0, 'old obligation escalated changed blocked source'
    assert not c.comments


@pytest.mark.parametrize('blocked_at', [None, 'invalid'])
@pytest.mark.parametrize('applied', [False, True])
def test_blocked_missing_clock_uses_revision(env, tmp_path, capsys, blocked_at, applied):
    c, path = prepare(env, tmp_path, capsys, applied, blocked_at)
    change(c, 'question')
    assert cli('apply', path) != 0
    capsys.readouterr()
    assert len(c.patches) == int(applied)
    assert h.record.recorded(c.cards['t_1']) is None
    env.setattr(h.record.time, 'time', lambda: h.NOW + 3600)
    assert cli('escalate', path) != 0
    assert not c.comments


def test_changed_blocked_owner_can_record_fresh_obligation(env, tmp_path, capsys):
    c, path = prepare(env, tmp_path, capsys, True)
    change(c, 'question')
    path.write_text(json.dumps({'task_id': 't_1', **h.obligation()}))
    assert cli('preview', path) == 0
    value = json.loads(capsys.readouterr().out)
    path.write_text(json.dumps({k: value[k] for k in ('op_id', 'request_sha256')}))
    assert cli('apply', path) == 0
    assert h.record.recorded(c.cards['t_1'])['op_id'] == value['op_id']
    assert c.cards['t_1']['blocking_question'] == 'Different decision'


def test_unchanged_blocked_control(env, tmp_path, capsys):
    c, path = prepare(env, tmp_path, capsys, True)
    c.add_comment('t_1', 'Owner discussion')
    assert cli('apply', path) == 0
    assert json.loads(capsys.readouterr().out)['replayed'] is True
    env.setattr(h.record.time, 'time', lambda: h.NOW + 3600)
    assert cli('escalate', path) == 0
    assert len(c.comments['t_1']) == 2
