"""Aurora courier boundaries; real CP/PG composition lives in the CP suite."""
import copy

import pytest

from hermes_cli.aurora_origin.owner import receive


def request():
    return {'id': 'request-one', 'from': 'gw:origin', 'to_gw': 'owner', 'coll': 'tasks',
            'key': 'work/default', 'action': 'create',
            'args': {'origin': {'gateway': 'origin', 'profile': 'default', 'session': 'chat'},
                     'create': {'title': 'finding'}}}


class Client:
    def __init__(self):
        self.calls = []

    def _request(self, method, path, *, body, publisher_token):
        self.calls.append((method, path, body, publisher_token))
        publication = body['publication']
        owner = {k: publication[k] for k in ('gateway', 'profile', 'board')}
        marker = {k: publication[k] for k in ('binding_id', 'version', 'origin')}
        marker.update(owner={**owner, 'task_id': 't_one'}, task_record_key='work/default/t_one')
        return {'card': {**owner, 'id': 't_one', 'version': 1,
                         'task_record_key': 'work/default/t_one', 'origin_bindings': [marker]}}

    def get_card(self, task_id):
        return {'card': {'id': task_id, 'version': 7}}


def test_accepted_marker_is_server_readback_not_delivery_receipt():
    client = Client()
    result = receive(request(), client, action='origin-create', profile='work', publisher_token='test')
    assert result['created'] is True and result['handoff_complete'] is False
    assert 'origin_receipt' not in result
    assert result['origin_creation']['binding']['owner']['task_id'] == 't_one'
    assert client.calls[0][1] == '/v1/cards'
    assert client.calls[0][2]['created_by'] == 'origin-courier'
    assert client.calls[0][2]['human_approved'] is False
    assert client.calls[0][3] == 'test'
    replay = receive(request(), client, action='origin-create', profile='work', publisher_token='test')
    assert replay == result and client.calls[1][2] == client.calls[0][2]


@pytest.mark.parametrize('fault', ['no-token', 'profile', 'sender', 'owner', 'unknown-option', 'creator', 'placeholder-foreign'])
def test_refused_inputs_make_no_request(fault):
    envelope = request()
    token = 'test'
    if fault == 'no-token': token = None
    if fault == 'profile': envelope['key'] = 'other/default'
    if fault == 'sender': envelope['from'] = 'gw:foreign'
    if fault == 'owner': envelope['to_gw'] = 'bad/owner'
    if fault == 'unknown-option': envelope['args']['create']['metadata'] = {'origin_bindings': []}
    if fault == 'creator': envelope['args']['creator'] = {'task_id': 'unproven'}
    if fault == 'placeholder-foreign': envelope['args']['create']['session_id'] = 'kanban-placement'
    client = Client()
    with pytest.raises(ValueError):
        receive(envelope, client, action='origin-create', profile='work', publisher_token=token)
    assert client.calls == []


def test_same_owner_placement_uses_explicit_origin_not_placeholder():
    envelope = request()
    envelope['args']['origin'] = {'gateway': 'owner', 'profile': 'work', 'session': 'intake-chat'}
    envelope['from'] = 'gw:owner'
    envelope['args']['create'].update(session_id='kanban-placement', tenant='babybear')
    client = Client()
    receive(envelope, client, action='origin-create', profile='work', publisher_token='test')
    assert client.calls[0][2]['owning_session_id'] == 'intake-chat'
    assert client.calls[0][2]['tenant'] == 'babybear'


def test_adopt_uses_canonical_version_and_preserves_handoff_boundary():
    envelope = request()
    envelope.update(action='origin-adopt', key='work/default/t_one')
    envelope['args'].pop('create')
    client = Client()
    result = receive(envelope, client, action='origin-adopt', profile='work', publisher_token='test')
    assert result['adopted'] is True and result['created'] is False
    assert result['handoff_complete'] is False
    assert client.calls[0][1] == '/v1/cards/t_one/origin-bindings'
    assert client.calls[0][2]['expected_version'] == 7


def test_delegated_context_refuses_direct_owner_and_cli(monkeypatch):
    import argparse
    from agent.delegation_context import delegated_child_context
    from hermes_cli import kanban
    client = Client()
    with delegated_child_context():
        with pytest.raises(ValueError, match='origin_delegated_mutation_forbidden'):
            receive(request(), client, action='origin-create', profile='work', publisher_token='test')
        for action in ('origin-create', 'origin-adopt'):
            assert kanban.kanban_command(argparse.Namespace(kanban_action=action)) != 0
    assert client.calls == []


def test_no_config_refuses_before_any_local_board_initialization(monkeypatch):
    import argparse
    from hermes_cli import aurora_kanban, control_plane, kanban
    monkeypatch.setattr(aurora_kanban, 'is_enabled', lambda: False)
    monkeypatch.setattr(control_plane, 'configured_url', lambda: '')
    for action in ('origin-create', 'origin-adopt'):
        assert kanban.kanban_command(argparse.Namespace(kanban_action=action)) == 2


def test_parser_registers_both_courier_verbs():
    import argparse
    from hermes_cli.kanban_parser import build_parser
    parser = argparse.ArgumentParser()
    build_parser(parser.add_subparsers(dest='command'))
    for verb in ('origin-create', 'origin-adopt'):
        args = parser.parse_args(['kanban', verb, '--request-file', '-', '--json'])
        assert args.kanban_action == verb and args.request_file == '-' and args.json


def test_complete_producer_payload_is_forwarded_without_overwriting_intent():
    envelope = request()
    create = {'title': 'finding', 'body': 'detail', 'assignee': 'worker', 'tenant': 'babybear',
              'idempotency_key': 'producer-key', 'priority': 3, 'goal_mode': True,
              'goal_max_turns': 12, 'max_runtime_seconds': 600, 'max_retries': 2,
              'skills': ['one'], 'requires': ['linux'], 'runs_on': 'worker',
              'initial_status': 'ready', 'human_request': 'Please investigate',
              'session_id': 'owning-chat', 'board': 'default'}
    envelope['args']['create'] = copy.deepcopy(create)
    client = Client()
    receive(envelope, client, action='origin-create', profile='work', publisher_token='test')
    payload = client.calls[0][2]
    expected = {k: v for k, v in create.items() if k not in {'board', 'session_id'}}
    expected.update(owning_session_id='owning-chat', created_by='origin-courier',
                    human_approved=False, publication=payload['publication'])
    from hermes_cli.aurora_origin.owner import _digest
    expected['courier_request_hash'] = _digest(envelope)
    assert payload == expected
    assert envelope['args']['create'] == create
    changed = copy.deepcopy(envelope)
    changed['args']['create']['body'] = 'changed'
    receive(changed, client, action='origin-create', profile='work', publisher_token='test')
    assert client.calls[1][2]['idempotency_key'] == 'producer-key'
    assert client.calls[1][2] != payload  # CP payload digest must conflict, not duplicate.


def test_default_ready_preserves_old_writer_wire_shape():
    client = Client()
    receive(request(), client, action='origin-create', profile='work', publisher_token='test')
    payload = client.calls[0][2]
    assert 'initial_status' not in payload  # CP's existing default is ready.
    assert 'courier_request_hash' not in payload
    from hermes_cli.aurora_origin.owner import _digest
    assert payload['idempotency_key'] == 'origin:' + _digest(request())


@pytest.mark.parametrize('supplied_key', [False, True])
def test_claim_view_and_saved_envelope_have_identical_owner_identity(supplied_key):
    saved = request()
    if supplied_key:
        saved['args']['create']['idempotency_key'] = 'producer-key'
    claimed = {**copy.deepcopy(saved), 'state': 'waiting', 'claims': 3,
               'current_version': None, 'result': {'status': 'pending'},
               'created_at': 123, 'done_at': None}
    client = Client()
    first = receive(claimed, client, action='origin-create', profile='work', publisher_token='test')
    assert receive(saved, client, action='origin-create', profile='work', publisher_token='test') == first
    assert client.calls[0][2] == client.calls[1][2]

@pytest.mark.parametrize('status,supplied_key', [(401, False), (403, False), (500, False), (None, False), (409, True)])
def test_owner_failure_never_uses_historical_recovery_without_eligible_conflict(status, supplied_key):
    from hermes_cli.control_plane import ControlPlaneError
    envelope = request()
    if supplied_key:
        envelope['args']['create']['idempotency_key'] = 'producer-key'
    class Refused:
        def __init__(self):
            self.paths = []

        def _request(self, method, path, **kwargs):
            self.paths.append(path)
            raise ControlPlaneError('unavailable', status=status)

    client = Refused()
    with pytest.raises(ControlPlaneError):
        receive(envelope, client, action='origin-create', profile='work', publisher_token='test')
    assert client.paths == ['/v1/cards']


def test_historical_recovery_sends_exact_claim_and_still_requires_server_binding():
    from hermes_cli.control_plane import ControlPlaneError
    envelope = {**request(), 'state': 'waiting', 'claims': 2, 'result': {'status': 'pending'}}
    class Recovery:
        def __init__(self):
            self.calls = []

        def _request(self, method, path, *, body, publisher_token):
            self.calls.append((path, body, publisher_token))
            if path == '/v1/cards':
                raise ControlPlaneError('conflict', status=409)
            return {'card': {'id': 't_one', 'gateway': 'owner', 'profile': 'work', 'board': 'default',
                'task_record_key': 'work/default/t_one', 'origin_bindings': []}}

    client = Recovery()
    with pytest.raises(ValueError, match='origin_authoritative_binding_missing'):
        receive(envelope, client, action='origin-create', profile='work', publisher_token='test')
    assert client.calls[1] == ('/v1/cards/origin-replay', {'request': envelope}, 'test')


@pytest.mark.parametrize('code,status', [('publication_historical_replay_unproven', 'pending'),
                                        ('publication_request_conflict', 'rejected')])
def test_historical_unknown_is_resumable_but_known_conflict_is_terminal(monkeypatch, capsys, code, status):
    import argparse
    import io
    import json
    from hermes_cli.aurora_origin import owner
    from hermes_cli.control_plane import ControlPlaneError
    def refused(*args, **kwargs):
        raise ControlPlaneError('private failure', status=409, detail={'detail': {'code': code}})
    monkeypatch.setattr(owner, 'receive', refused)
    monkeypatch.setattr(owner.sys, 'stdin', io.StringIO('{}'))
    monkeypatch.setattr(owner, 'get_secret_str', lambda key: 'test')
    args = argparse.Namespace(request_file='-', kanban_action='origin-create')
    assert owner.command(args, object(), True) == 1
    assert json.loads(capsys.readouterr().out) == {'status': status, 'code': 'origin_owner_unavailable',
                                                'handoff_complete': False}
