"""Settlement verdict order and the card evidence it certifies. [daveey]"""
from types import SimpleNamespace

import pytest

from hermes_session_state_collect import collect
from hermes_session_state_settlement import evidence, settle

SECTIONS = ('needs_you', 'stuck', 'running', 'waiting', 'ready', 'done')
COMPLETE = {'state': 'complete'}


def _panel(groups=(), **rows):
    return {'sections': {s: list(rows.get(s, ())) for s in SECTIONS}, 'groups': list(groups)}


def _parts(**turn):
    return {'muted': False, 'generation': 3, 'started': True,
            'turn': {'state': 'completed', 'generation': 3, **turn}}


def _snapshot(asks=()):
    return {'asks': list(asks), 'work': []}


@pytest.mark.parametrize('panel, asks', [
    (_panel(needs_you=[{}]), []),
    (_panel(), [{'id': 'ask', 'question': 'Proceed?'}]),
    (_panel(groups=[{'section': 'needs_you'}]), []),
])
def test_each_human_ask_source_alone_is_needs_you(panel, asks):
    assert settle(_parts(), panel, _snapshot(asks), COMPLETE, []) == ('needs_you', 'stuck', 'human_ask')


def test_retained_child_failure_outranks_an_open_wait():
    failures = [{'id': 'subagent:child', 'generation': 2, 'state': 'failed'}]
    verdict = settle(_parts(), _panel(waiting=[{}]), _snapshot(), COMPLETE, failures)
    assert verdict == ('attention', 'attention', 'linked_work_unsuccessful')


@pytest.mark.parametrize('failure, reason', [
    ('own_turn', 'turn_failed'), ('process:build', 'linked_work_unsuccessful')])
def test_retained_failure_names_its_owner(failure, reason):
    failures = [{'id': failure, 'generation': 3, 'state': 'failed'}]
    assert settle(_parts(), _panel(), _snapshot(), COMPLETE, failures) == ('attention', 'attention', reason)


@pytest.mark.parametrize('turn, reason', [
    ({'state': 'interrupted', 'reason': 'notice_tail'}, 'notice_tail'),
    ({'state': 'interrupted', 'reason': 'unrecognised'}, 'interrupted'),
    ({'state': 'failed', 'reason': 'notice_tail'}, 'turn_failed'),
])
def test_unsuccessful_own_turn_is_never_done(turn, reason):
    assert settle(_parts(**turn), _panel(), _snapshot(), COMPLETE, []) == ('attention', 'attention', reason)


def _card(key, section, blocked_on=None, linked=True):
    return SimpleNamespace(key=key, section=section, blocked_on=blocked_on, linked=linked)


def test_only_linked_open_cards_are_settlement_work(db):
    parts = collect(db, 'chat')['parts']
    cards = {c.key: c for c in (
        _card('run', 'running'), _card('wait', 'waiting', 'ci'), _card('finished', 'done'),
        _card('closure', 'running', linked=False))}
    snapshot, coverage, _revisions, _failures = evidence(parts, cards, [], now=1000, errors={})
    work = [(w['id'], w['state']) for w in snapshot['work'] if w['kind'] == 'card']
    assert work == [('card:run', 'running'), ('card:wait', 'waiting')]
    assert snapshot['sources']['cards']['coverage'] == 'complete'
    assert coverage['state'] == 'complete'


def test_unknown_card_withdraws_card_coverage(db):
    parts = collect(db, 'chat')['parts']
    cards = {'lost': _card('lost', 'running', 'unknown')}
    snapshot, coverage, _revisions, _failures = evidence(parts, cards, [], now=1000, errors={})
    assert snapshot['sources']['cards']['coverage'] == 'unknown'
    assert coverage['state'] != 'complete'


def test_receipt_without_turn_evidence_keeps_an_empty_mapping():
    from hermes_session_state_settlement import receipt

    parts = {'identity': {'gateway': 'local'}, 'generation': 3}
    assert receipt(parts, COMPLETE, {}, [])['turn_evidence'] == {}
