"""Card, ask and header projections of the one classification. [daveey]"""
import copy
import time

import pytest

from hermes_cli import kanban_db as kb
from hermes_session_state_collect import collect
from hermes_session_state_panel_helpers import key
from hermes_session_state_reducer import reduce
from hermes_session_state_unified import _asks, _blocked, _cards
from tests.session_state import test_session_state_replica_closure as helpers

replica = helpers.replica

GRAPH = {'parents': {}, 'episodes': {}}


def _card(view, **fields):
    row = {'state_key': 'default/work', 'id': 'work', 'board': 'default', 'gateway': 'local',
           'profile': 'default', 'status': 'blocked', **fields}
    bundle = {'tasks': [row], 'closure': []}
    return _cards(bundle, {'classified': {key(row): view}}, GRAPH)['default/work']


def test_unreadable_source_withdraws_the_block_reason_and_red():
    view = {'section': 'needs_you', 'wait_kind': 'ci'}
    assert _card(view).blocked_on == 'human' and _card(view).red
    for field in ('stale', 'partial_source_unknown'):
        card = _card(view, **{field: True})
        assert card.blocked_on == 'unknown' and not card.red
        assert card.source['freshness'] == 'unknown'


def test_resolved_episode_is_not_red():
    assert not _card({'section': 'needs_you'}, resolution={'request_id': 'one'}).red


def test_detail_run_and_eta_projection():
    assert _card({'situation': 'Approve the deploy'}).detail == 'Approve the deploy'
    assert _card({}).detail == ''
    assert _card({}, current_run_id=7).run == {'id': 7}
    assert _card({}).run is None
    assert _card({'wait_eta': 5.5}).eta == 5.5
    assert _card({'wait_eta': '5.5'}).eta is None


def test_ready_work_waits_on_capacity_and_other_idle_work_on_its_agent():
    assert _blocked({'section': 'ready'}) == 'capacity'
    assert _blocked({'section': 'waiting'}) == 'agent'


def test_parked_wait_with_a_current_kind_keeps_that_kind():
    view = {'section': 'waiting', 'evidence_state': 'unknown', 'parked': True, 'last_wait_kind': 'ci'}
    assert _blocked(view) == 'unknown'
    assert _blocked({**view, 'wait_kind': 'ci'}) == 'ci'


def test_ask_question_prefers_the_situation_then_the_title():
    panel = {'sections': {'needs_you': [{'key': 'one', 'title': 'Deploy', 'situation': 'Ship now?'},
                                        {'key': 'two', 'title': 'Rollback'}]}}
    assert [ask.question for ask in _asks(panel, {})] == ['Ship now?', 'Rollback']


def test_foreign_settlement_history_is_not_adopted(db):
    inputs = collect(db, 'chat')
    identity = inputs['parts']['identity']
    failure = {'id': 'subagent:child', 'generation': 0, 'state': 'failed'}
    inputs['previous_state'] = {'settlement': {
        'status_version': 1, 'identity': {**identity, 'session_id': 'another-chat'}, 'failures': [failure]}}
    foreign = reduce(inputs, now=1000)
    assert foreign.settlement['failures'] == []
    assert foreign.header.status != 'attention'
    inputs['previous_state']['settlement']['identity'] = copy.deepcopy(identity)
    assert reduce(inputs, now=1000).settlement['failures'] == [failure]


def test_control_ask_is_a_counted_needs_you_row(db):
    inputs = collect(db, 'chat')
    inputs['parts']['control_asks'] = [{'id': 'approval-one', 'question': 'Proceed?'}, {'id': 'bare'}]
    state = reduce(inputs, now=1000)
    assert [(row['key'], row['title']) for row in state.sections['needs_you']] == [
        ('control:approval-one', 'Proceed?'), ('control:bare', 'Needs your response')]
    assert state.header.counts['needs_you'] == 2


def test_local_presentation_reads_through_the_captured_replica(db, board, replica, monkeypatch):
    from hermes_cli import kanban_session_wait_rows as wait_rows

    task = kb.create_task(board, title='Deploy', assignee='worker', session_id='chat')
    seen = {}
    original = wait_rows._local_wait_info

    def record(conn, ids, *args, replica=..., **kwargs):
        seen.update({tid: replica is not None and replica is not ... for tid in ids})
        return original(conn, ids, *args, replica=replica, **kwargs)

    monkeypatch.setattr(wait_rows, '_local_wait_info', record)
    collect(db, 'chat')
    assert seen == {task: True, 'child': False, 'parent': False}


@pytest.mark.parametrize('ask', [False, True])
def test_delivery_colour_applies_only_to_a_waiting_header(db, board, ask):
    task = kb.create_task(board, title='Deploy', assignee='worker', session_id='chat')
    inputs = collect(db, 'chat')
    inputs['dependency_graph']['rows'][f'default/{task}'].update(
        status='scheduled', block_kind='time',
        wait={'wait_kind': 'ci', 'wait_state': 'external_running', 'waiting_on': 'ci'})
    if ask:
        inputs['parts']['control_asks'] = [{'id': 'approval-one', 'question': 'Proceed?'}]
    state = reduce(inputs, now=time.time())
    assert state.cards[f'default/{task}'].wait_kind == 'ci'
    assert (state.header.status, state.header.colour) == (
        ('needs_you', 'red') if ask else ('waiting', 'light_blue'))


def test_ask_identity_and_choices_project_from_the_row():
    options = [{'id': 'a', 'label': 'Ship'}]
    panel = {'sections': {'needs_you': [{'key': 'row-one', 'title': 'Deploy', 'request_id': 'req-1',
                                         'options': options},
                                        {'key': 'row-two', 'title': 'Rollback'}]}}
    asks = _asks(panel, {})
    assert [(a.id, a.choices) for a in asks] == [('req-1', options), ('row-two', [])]
    asks[0].choices[0]['label'] = 'changed'
    assert options[0]['label'] == 'Ship'


def test_card_title_and_lifecycle_fall_back_to_the_id_and_unknown():
    card = _card({}, status=None)
    assert (card.title, card.lifecycle) == ('work', 'unknown')
    card = _card({}, title='Deploy')
    assert (card.title, card.lifecycle) == ('Deploy', 'blocked')


@pytest.mark.parametrize('section', ['running', 'done'])
def test_running_and_done_cards_are_not_blocked(section):
    assert _blocked({'section': section, 'wait_kind': 'ci'}) is None
    assert _blocked({'section': section}) is None


def test_overdue_triage_is_red_without_a_human_ask():
    assert _card({'section': 'stuck', 'attention': 'triage_overdue'}).red
    assert not _card({'section': 'stuck'}).red
    assert not _card({'section': 'stuck', 'attention': 'triage'}).red


def test_control_asks_project_question_and_choices(db):
    inputs = collect(db, 'chat')
    choices = [{'id': 'yes', 'label': 'Yes'}]
    inputs['parts']['control_asks'] = [{'id': 'approval-one', 'question': 'Proceed?', 'choices': choices},
                                       {'id': 'bare'}]
    state = reduce(inputs, now=1000)
    assert [(a.id, a.question, a.choices) for a in state.asks] == [
        ('approval-one', 'Proceed?', choices), ('bare', '', [])]


def test_header_pips_drop_only_the_display_label(db):
    inputs = collect(db, 'chat')
    inputs['parts']['control_asks'] = [{'id': 'approval-one', 'question': 'Proceed?'}]
    state = reduce(inputs, now=1000)
    assert state.header.pips == [{'section': 'needs_you', 'count': 1}]
