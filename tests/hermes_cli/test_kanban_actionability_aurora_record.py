"""`record-actionability` on Aurora: explicit owner obligation recorded into card metadata. [daveey]"""
from __future__ import annotations

import argparse
import copy
import json
import sys
import types

import pytest

from hermes_cli import kanban_actionability_aurora as aurora
from hermes_cli import kanban_actionability_aurora_record as record
from hermes_cli import kanban_actionability_recovery_cli as rec
from tests.hermes_cli import test_kanban_actionability_aurora as support

NOW = support.NOW
card = support.card
AGENT_ENV = ('HERMES_SESSION_KEY', 'HERMES_SESSION_ID', 'HERMES_SESSION_SOURCE', 'HERMES_RPC_SOCKET',
             'HERMES_KERNEL_SENTINEL')


class Client(support.FakeClient):
    def __init__(self, cards, **kw):
        super().__init__(cards, **kw)
        self.patches, self.comments = [], {}
        self.comment_keys = {}
        for c in self.cards.values():
            c.setdefault('version', 0)

    def get_card(self, cid):
        out = super().get_card(cid)
        out['comments'] = list(self.comments.get(cid, []))
        out['actionability_fence_version'] = 1
        return copy.deepcopy(out)

    def update_card(self, cid, body):
        c = self.cards[cid]
        if body.get('expected_version', c['version']) != c['version']:
            raise ValueError('card_version_conflict')
        self.patches.append((cid, json.loads(json.dumps(body))))
        c['metadata'] = {**(c.get('metadata') or {}), **body.get('metadata', {})}
        c['version'] += 1
        return {'card': copy.deepcopy(c), 'actionability_fence_version': 1}

    def add_comment(self, cid, body, *, author='user', idempotency_key=None, expected_version=None):
        key = (cid, idempotency_key)
        if idempotency_key and key in self.comment_keys:
            assert self.comment_keys[key] == (body, author)
            return {'replayed': True, 'actionability_fence_version': 1}
        if expected_version is not None and self.cards[cid]['version'] != expected_version:
            raise ValueError('card_version_conflict')
        self.comments.setdefault(cid, []).append({'author': author, 'body': body})
        if idempotency_key:
            self.comment_keys[key] = (body, author)
        return {'ok': True, 'replayed': False, 'actionability_fence_version': 1}


@pytest.fixture
def env(monkeypatch, tmp_path):
    module = types.ModuleType('hermes_cli.aurora_kanban')
    module.AuroraKanbanError = support.FakeHTTPError
    module.is_enabled = lambda: True

    def patch_card(cid, fields, *, actor='user', client=None):
        return client.update_card(cid, {'actor': actor, **fields})
    module.patch_card = patch_card
    monkeypatch.setitem(sys.modules, 'hermes_cli.aurora_kanban', module)
    monkeypatch.setattr(record, '_store', lambda: tmp_path / 'store')
    for name in AGENT_ENV:
        monkeypatch.delenv(name, raising=False)
    return monkeypatch


def obligation(owner=None, deadline=NOW + 3600):
    return {'owner': owner or {'kind': 'assignee', 'refs': ['default']}, 'action': 'decide_scope',
            'instruction': 'Decide whether to re-park', 'prerequisite': 'Owner decision',
            'trigger': 'Owner records a decision', 'evidence': ['census-pre-1796112738'], 'deadline_at': deadline}


def blocked(**kw):
    return card('t_1', 'blocked', blocked_at='2026-11-30T01:00:00+00:00', **kw)


def cli(operation, path):
    return rec.command(argparse.Namespace(operation=operation, request_file=str(path)))


def test_preview_apply_escalate_through_cli_and_census_reads_contract(env, tmp_path, capsys):
    client = Client([blocked()])
    env.setattr(aurora, 'client_if_enabled', lambda: client)
    env.setattr(record.time, 'time', lambda: NOW)
    row = aurora.report(client, now=NOW)['rows'][0]
    assert 'escalation_deadline_missing' in row['violations']
    path = tmp_path / 'req.json'
    path.write_text(json.dumps({'task_id': 't_1', **obligation()}))
    assert cli('preview', path) == 0
    value = json.loads(capsys.readouterr().out)
    assert value['issued'] is False and not client.patches
    path.write_text(json.dumps({'op_id': value['op_id'], 'request_sha256': value['request_sha256']}))
    assert cli('apply', path) == 0
    assert json.loads(capsys.readouterr().out)['state'] == 'recorded'
    assert len(client.patches) == 1 and set(client.patches[0][1]['metadata']) == {record.KEY}
    row = aurora.report(client, now=NOW)['rows'][0]
    assert 'escalation_deadline_missing' not in row['violations']
    assert row['escalation']['at'] == NOW + 3600
    assert any('actionability_contract=' + value['op_id'] in ref for ref in row['source_refs'])
    # Not yet due: no comment.
    assert cli('escalate', path) == 1
    assert not client.comments
    capsys.readouterr()
    env.setattr(record.time, 'time', lambda: NOW + 3600)
    assert cli('escalate', path) == 0
    assert json.loads(capsys.readouterr().out)['replayed'] is False
    assert cli('escalate', path) == 0  # idempotent: the marker is already on the card
    assert json.loads(capsys.readouterr().out)['replayed'] is True
    assert len(client.comments['t_1']) == 1 and 'default' in client.comments['t_1'][0]['body']


def test_apply_is_idempotent_by_op_id(env):
    client = Client([blocked()])
    value = record.preview(client, 't_1', now=NOW, **obligation())
    again = record.preview(client, 't_1', now=NOW, **obligation())
    assert again['op_id'] == value['op_id'] and again['request_sha256'] == value['request_sha256']
    first = record.apply(client, value['op_id'], value['request_sha256'], now=NOW)
    second = record.apply(client, value['op_id'], value['request_sha256'], now=NOW)
    assert (first['replayed'], second['replayed']) == (False, True)
    assert len(client.patches) == 1


def test_different_contract_for_same_park_is_refused(env):
    client = Client([blocked()])
    a = record.preview(client, 't_1', now=NOW, **obligation())
    record.apply(client, a['op_id'], a['request_sha256'], now=NOW)
    b = record.preview(client, 't_1', now=NOW, **obligation(deadline=NOW + 7200))
    with pytest.raises(ValueError, match='different contract'):
        record.apply(client, b['op_id'], b['request_sha256'], now=NOW)
    assert len(client.patches) == 1


def test_digest_mismatch_and_unknown_op_never_write(env):
    client = Client([blocked()])
    a = record.preview(client, 't_1', now=NOW, **obligation())
    with pytest.raises(ValueError, match='digest'):
        record.apply(client, a['op_id'], '0' * 64)
    with pytest.raises(ValueError, match='unavailable'):
        record.apply(client, 'aa-nope', a['request_sha256'])
    with pytest.raises(ValueError, match='unavailable'):
        record.apply(client, '../x', a['request_sha256'])
    assert not client.patches


def test_stale_preview_after_reassignment_is_refused(env):
    client = Client([blocked()])
    a = record.preview(client, 't_1', now=NOW, **obligation())
    client.cards['t_1']['assignee'] = 'bb-tuner'
    with pytest.raises(ValueError, match='stale'):
        record.apply(client, a['op_id'], a['request_sha256'])
    assert not client.patches


@pytest.mark.parametrize('owner', [{'kind': 'assignee', 'refs': ['bb-tuner']},
                                   {'kind': 'owning_session', 'refs': ['s1']},
                                   {'kind': 'assignee', 'refs': ['default', 'x']}])
def test_owner_must_be_the_existing_owner(env, owner):
    client = Client([blocked()])
    with pytest.raises(ValueError, match='owner unavailable'):
        record.preview(client, 't_1', now=NOW, **obligation(owner=owner))


def test_owning_session_owner_for_unassigned_card(env):
    client = Client([blocked(assignee=None, owning_session_id='sess_a')])
    owner = {'kind': 'owning_session', 'refs': ['sess_a']}
    a = record.preview(client, 't_1', now=NOW, **obligation(owner=owner))
    record.apply(client, a['op_id'], a['request_sha256'], now=NOW)
    row = aurora.report(client, now=NOW)['rows'][0]
    assert row['owner'] == owner and row['escalation']['at'] == NOW + 3600


@pytest.mark.parametrize('deadline', [NOW + 15 * 86400, 1, True, 'x'])
def test_no_invented_or_unbounded_deadline(env, deadline):
    client = Client([blocked()])
    with pytest.raises(ValueError, match='deadline'):
        record.preview(client, 't_1', now=NOW, **obligation(deadline=deadline))


def test_agent_caller_must_be_owning_chat_or_assignee(env):
    client = Client([blocked(owning_session_id='sess_own')])
    env.setenv('HERMES_SESSION_ID', 'sess_other')
    env.setattr('hermes_cli.profiles.current_profile_name', lambda default=None: 'bb-tuner')
    with pytest.raises(PermissionError):
        record.preview(client, 't_1', now=NOW, **obligation())
    env.setenv('HERMES_SESSION_ID', 'sess_own')
    assert record.preview(client, 't_1', now=NOW, **obligation())['state'] == 'previewed'
    env.setenv('HERMES_SESSION_ID', 'sess_other')
    env.setattr('hermes_cli.profiles.current_profile_name', lambda default=None: 'default')
    assert record.preview(client, 't_1', now=NOW, **obligation())['state'] == 'previewed'


def test_unauthorized_apply_refuses_with_exit_2(env, tmp_path, capsys):
    client = Client([blocked()])
    env.setattr(aurora, 'client_if_enabled', lambda: client)
    a = record.preview(client, 't_1', now=NOW, **obligation())
    env.setenv('HERMES_SESSION_ID', 'sess_other')
    env.setattr('hermes_cli.profiles.current_profile_name', lambda default=None: 'bb-tuner')
    path = tmp_path / 'req.json'
    path.write_text(json.dumps({'op_id': a['op_id'], 'request_sha256': a['request_sha256']}))
    assert cli('apply', path) == 2
    assert 'not authorized' in capsys.readouterr().err and not client.patches


def test_census_ignores_contract_from_a_previous_park(env):
    client = Client([card('t_1', 'scheduled', metadata={'scheduled_until': '2026-11-30T02:00:00+00:00'})])
    a = record.preview(client, 't_1', now=NOW, **obligation())
    record.apply(client, a['op_id'], a['request_sha256'], now=NOW)
    assert record.recorded(client.cards['t_1'])
    client.cards['t_1']['metadata']['scheduled_until'] = '2026-11-30T05:00:00+00:00'
    assert record.recorded(client.cards['t_1']) is None
    client.cards['t_1']['metadata']['scheduled_until'] = '2026-11-30T02:00:00+00:00'
    client.cards['t_1']['metadata'][record.KEY]['request']['deadline_at'] += 1  # tampered request
    assert record.recorded(client.cards['t_1']) is None


@pytest.mark.parametrize('field,value', [
    ('deadline_at', NOW + 10 ** 7),
    ('facts', {'status': 'ready'}),
    ('owner', {'kind': 'assignee', 'refs': ['other']}),
    ('task_id', 't_other'),
])
def test_census_rejects_record_fields_not_bound_to_request(env, field, value):
    client = Client([blocked()])
    a = record.preview(client, 't_1', now=NOW, **obligation())
    record.apply(client, a['op_id'], a['request_sha256'], now=NOW)
    contract = client.cards['t_1']['metadata'][record.KEY]
    # Keep the top-level fields valid for this card so only request binding rejects it.
    contract['request'][field] = value
    contract['request_sha256'] = record.digest(record.canonical(contract['request']))
    assert record.recorded(client.cards['t_1']) is None
    row = aurora.report(client, now=NOW)['rows'][0]
    assert 'escalation_deadline_missing' in row['violations']


def test_census_rejects_tampered_top_level_deadline(env):
    client = Client([blocked()])
    a = record.preview(client, 't_1', now=NOW, **obligation())
    record.apply(client, a['op_id'], a['request_sha256'], now=NOW)
    client.cards['t_1']['metadata'][record.KEY]['deadline_at'] = NOW + 10 ** 7
    assert record.recorded(client.cards['t_1']) is None
    assert 'escalation_deadline_missing' in aurora.report(client, now=NOW)['rows'][0]['violations']


@pytest.mark.parametrize('frozen', [[1], None, 1, 'preview'])
def test_non_object_frozen_preview_returns_cli_error(env, tmp_path, capsys, frozen):
    client = Client([blocked()])
    env.setattr(aurora, 'client_if_enabled', lambda: client)
    a = record.preview(client, 't_1', now=NOW, **obligation())
    (record._store() / f"{a['op_id']}.json").write_text(json.dumps(frozen))
    path = tmp_path / 'req.json'
    path.write_text(json.dumps({'op_id': a['op_id'], 'request_sha256': a['request_sha256']}))
    assert cli('apply', path) == 1
    assert 'frozen' in capsys.readouterr().err
    assert not client.patches


def test_escalate_requires_recorded_contract(env):
    client = Client([blocked()])
    a = record.preview(client, 't_1', now=NOW, **obligation())
    with pytest.raises(ValueError, match='recorded on the card'):
        record.escalate(client, a['op_id'], a['request_sha256'], now=NOW + 10 ** 6)
    assert not client.comments
