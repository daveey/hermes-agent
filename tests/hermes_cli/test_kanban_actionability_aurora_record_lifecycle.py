"""Recorded Aurora obligations cannot survive a new triage episode or terminal state. [daveey]"""
import argparse
import json

import pytest

from tests.hermes_cli import test_kanban_actionability_aurora_record as h


env = h.env


def public_cli(operation, path):
    from hermes_cli.kanban import kanban_command
    return kanban_command(argparse.Namespace(kanban_action='record-actionability', operation=operation,
                                             request_file=str(path), board=None))


def test_unchanged_triage_contract_control(env):
    client = h.Client([h.card('t_1', 'triage', blocking_question='Original owner decision')])
    value = h.record.preview(client, 't_1', now=h.NOW, **h.obligation())
    h.record.apply(client, value['op_id'], value['request_sha256'], now=h.NOW)
    assert h.record.recorded(client.cards['t_1'])
    assert h.record.apply(client, value['op_id'], value['request_sha256'], now=h.NOW)['replayed']
    h.record.escalate(client, value['op_id'], value['request_sha256'], now=h.NOW + 3600)
    assert len(client.comments['t_1']) == 1


@pytest.mark.parametrize('question', ['Original owner decision', 'Different owner decision'])
def test_new_triage_episode_does_not_resurrect_obligation(env, question):
    client = h.Client([h.card('t_1', 'triage', blocking_question='Original owner decision')])
    value = h.record.preview(client, 't_1', now=h.NOW, **h.obligation())
    h.record.apply(client, value['op_id'], value['request_sha256'], now=h.NOW)
    client.cards['t_1'].update(status='running', current_run_id='new-run', version=2)
    assert h.record.recorded(client.cards['t_1']) is None
    client.cards['t_1'].update(status='triage', current_run_id=None, version=3, blocking_question=question)
    assert h.record.recorded(client.cards['t_1']) is None
    assert 'escalation_deadline_missing' in h.aurora.report(client, now=h.NOW)['rows'][0]['violations']
    with pytest.raises(ValueError, match='recorded on the card'):
        h.record.escalate(client, value['op_id'], value['request_sha256'], now=h.NOW + 3600)
    with pytest.raises(ValueError, match='stale'):
        h.record.apply(client, value['op_id'], value['request_sha256'], now=h.NOW)
    assert len(client.patches) == 1 and not client.comments
    fresh = h.record.preview(client, 't_1', now=h.NOW, **h.obligation())
    assert fresh['op_id'] != value['op_id']
    h.record.apply(client, fresh['op_id'], fresh['request_sha256'], now=h.NOW)
    assert h.record.recorded(client.cards['t_1'])['op_id'] == fresh['op_id']


@pytest.mark.parametrize('status', ['done', 'archived', 'cancelled'])
def test_terminal_cards_refuse_new_obligations_through_cli(env, tmp_path, capsys, status):
    from hermes_cli import kanban_cli_native
    env.setattr(kanban_cli_native, 'offered', lambda args: None)
    client = h.Client([h.card('t_1', status)])
    env.setattr(h.aurora, 'client_if_enabled', lambda: client)
    env.setattr(h.record.time, 'time', lambda: h.NOW)
    request = tmp_path / 'request.json'
    request.write_text(json.dumps({'task_id': 't_1', **h.obligation()}))
    assert public_cli('preview', request) != 0
    assert 'terminal' in capsys.readouterr().err
    assert not client.patches and not client.comments
    assert not h.record._store().exists()


@pytest.mark.parametrize('status', ['done', 'archived', 'cancelled'])
def test_terminal_cards_refuse_apply_and_escalate_of_a_valid_old_preview(env, status):
    client = h.Client([h.blocked()])
    value = h.record.preview(client, 't_1', now=h.NOW, **h.obligation())
    h.record.apply(client, value['op_id'], value['request_sha256'], now=h.NOW)
    client.cards['t_1']['status'] = status
    assert h.record.recorded(client.cards['t_1']) is None
    for operation in (h.record.apply, h.record.escalate):
        with pytest.raises(ValueError, match='terminal'):
            operation(client, value['op_id'], value['request_sha256'], now=h.NOW + 3600)
    assert len(client.patches) == 1 and not client.comments


def test_terminal_record_is_ignored_even_with_matching_signed_facts(env):
    client = h.Client([h.blocked()])
    value = h.record.preview(client, 't_1', now=h.NOW, **h.obligation())
    h.record.apply(client, value['op_id'], value['request_sha256'], now=h.NOW)
    c = client.cards['t_1']
    c['status'] = 'done'
    contract = c['metadata'][h.record.KEY]
    contract['facts'] = h.record.bound_facts(c)
    contract['request']['facts'] = contract['facts']
    contract['request_sha256'] = h.record.digest(h.record.canonical(contract['request']))
    assert h.record.recorded(c) is None


@pytest.mark.parametrize('status', ['triage', 'review', 'todo', 'ready', 'running', 'scheduled'])
@pytest.mark.parametrize('version', [None, True, '1'])
def test_episode_contract_requires_a_canonical_integer_revision(env, version, status):
    client = h.Client([h.card('t_1', status)])
    value = h.record.preview(client, 't_1', now=h.NOW, **h.obligation())
    h.record.apply(client, value['op_id'], value['request_sha256'], now=h.NOW)
    client.cards['t_1']['version'] = version
    assert h.record.recorded(client.cards['t_1']) is None


def test_triage_revision_is_conservative_but_comments_do_not_invalidate(env):
    client = h.Client([h.card('t_1', 'triage')])
    value = h.record.preview(client, 't_1', now=h.NOW, **h.obligation())
    h.record.apply(client, value['op_id'], value['request_sha256'], now=h.NOW)
    client.add_comment('t_1', 'Unrelated owner discussion')
    assert h.record.recorded(client.cards['t_1'])
    # No triage episode token exists on the server: even an unrelated metadata edit invalidates
    # the decision snapshot, instead of guessing that a same-status revision is the same episode.
    client.update_card('t_1', {'metadata': {'other': 'updated'}})
    assert h.record.recorded(client.cards['t_1']) is None
