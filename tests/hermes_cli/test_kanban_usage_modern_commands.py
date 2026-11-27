"""Approved singleton CLI discriminant and exact command isolation. [daveey]"""
import json

import pytest

from hermes_cli import kanban_usage_disposition as issuer
from hermes_cli import kanban_usage_selection as selection
from hermes_cli.kanban_selfwork_exception import Refused


KIND = 'modern_failed_native_choice_v1'


def selected():
    policy, tasks = selection.candidate(KIND)
    return dict(version=1, authority_kind=KIND, request=selection.REQUEST,
                decision_operation=selection.DECISION, historical_cutoff=policy.cutoff,
                proposal_sha256=policy.sha256, tasks=tasks)


def test_prepare_modern_amendment_preserves_complete_singleton_and_has_no_authority(tmp_path, capsys):
    value = selected()
    path = tmp_path / 'selected.json'
    path.write_text(json.dumps(value))
    candidate = selection._DATA / 'modern-v1.json'
    assert issuer.main(['prepare-modern-amendment', str(candidate), str(path)]) == 0
    result = json.loads(capsys.readouterr().out)
    assert result['active'] is False
    assert result['proposal']['selected'] == value
    assert result['proposal']['usage_remains_unknown'] is True
    assert result['proposal']['additional_budget'] is False
    assert result['proposal']['independent_holds_preserved'] is True
    assert json.loads(result['native_scope']) == result['proposal']


@pytest.mark.parametrize('command', ['ratify', 'ratify-amendment', 'prepare-amendment'])
def test_other_authority_commands_refuse_modern_before_opening_board(tmp_path, capsys, command):
    path = tmp_path / 'selected.json'
    path.write_text(json.dumps(selected()))
    args = [command]
    if command.startswith('prepare'):
        args.append(str(selection._DATA / 'modern-v1.json'))
    assert issuer.main([*args, str(path)]) == 1
    assert json.loads(capsys.readouterr().out)['reason'] == 'historical_command_authority_mismatch'


def test_unapproved_singleton_discriminant_cannot_be_alias_authority():
    with pytest.raises(Refused, match='selection_authority_kind_invalid'):
        selection.candidate('modern_failed_singleton_native_choice_v1')
