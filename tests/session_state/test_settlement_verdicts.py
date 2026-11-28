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
    kept = {'generation': 3, 'admitted': ['lease:one'], 'settled': []}
    assert receipt({**parts, 'evidence': kept}, COMPLETE, {}, [])['turn_evidence'] == kept


def _work(*items):
    return {'asks': [], 'work': [dict(item) for item in items]}


UNKNOWN = {'evidence_state': 'unknown'}
OTHER_TURN = {'state': 'running', 'generation': 2}
OPEN = ('waiting', 'waiting', 'linked_work_open')
DONE = ('done', 'done', 'work_settled')


@pytest.mark.parametrize('parts, panel, snapshot, coverage, verdict', [
    ({**_parts(), 'muted': True}, _panel(needs_you=[{}]), _work(), COMPLETE, ('muted', 'blocked', 'muted')),
    (_parts(), _panel(stuck=[{}], running=[{}]), _work(), COMPLETE, ('stuck', 'stuck', 'linked_work_stuck')),
    (_parts(), _panel(groups=[{'section': 'stuck'}]), _work(), COMPLETE, ('stuck', 'stuck', 'linked_work_stuck')),
    (_parts(), _panel(groups=[{'section': 'waiting'}]), _work(), COMPLETE, DONE),
    (_parts(state='running'), _panel(running=[{}]), _work(), COMPLETE, ('running', 'waiting', 'own_turn_active')),
    (_parts(**OTHER_TURN), _panel(running=[{}]), _work(), COMPLETE, ('running', 'waiting', 'linked_work_running')),
    (_parts(**OTHER_TURN), _panel(), _work(), COMPLETE, ('attention', 'attention', 'turn_generation_mismatch')),
    (_parts(), _panel(waiting=[UNKNOWN]), _work(), COMPLETE, ('waiting', 'none', 'linked_status_unknown')),
    (_parts(), _panel(ready=[UNKNOWN]), _work(), COMPLETE, ('waiting', 'none', 'linked_status_unknown')),
    (_parts(), _panel(waiting=[{**UNKNOWN, 'parked': True}]), _work(), COMPLETE, OPEN),
    (_parts(), _panel(waiting=[{'parked': False}]), _work(), COMPLETE, OPEN),
    (_parts(), _panel(ready=[{}]), _work(), COMPLETE, OPEN),
    (_parts(), _panel(waiting=[{}, {'wait_kind': 'ci'}]), _work(), COMPLETE,
     ('waiting', 'external', 'linked_work_open')),
    (_parts(), _panel(waiting=[{'wait_kind': 'agent'}]), _work(), COMPLETE, OPEN),
    (_parts(), _panel(), _work({'state': 'running'}), {'state': 'unknown'}, OPEN),
    (_parts(), _panel(), _work({'state': 'watching', 'passive': True}), COMPLETE, DONE),
    (_parts(), _panel(), _work({'state': 'scheduled', 'passive': True}), COMPLETE, DONE),
    (_parts(), _panel(), _work({'state': 'scheduled'}), COMPLETE, OPEN),
    (_parts(), _panel(), _work({'state': 'running', 'passive': True}), COMPLETE, OPEN),
    (_parts(), _panel(), _work({'state': 'watching'}), COMPLETE,
     ('attention', 'attention', 'linked_work_unsuccessful')),
    (_parts(), _panel(), _work({'state': 'succeeded'}), COMPLETE, DONE),
    (_parts(), _panel(), _work(), {'state': 'unknown'}, ('unknown', 'none', 'source_unknown')),
    ({**_parts(state='never_started'), 'started': False}, _panel(), _work(), COMPLETE, ('idle', 'none', 'empty')),
    ({**_parts(state='never_started', generation=2), 'started': False}, _panel(), _work(), COMPLETE,
     ('idle', 'none', 'empty')),
    (_parts(state='never_started'), _panel(), _work(), COMPLETE, ('attention', 'attention', 'interrupted')),
    ({**_parts(), 'started': False}, _panel(), _work(), COMPLETE, DONE),
])
def test_verdict_precedence(parts, panel, snapshot, coverage, verdict):
    assert settle(parts, panel, snapshot, coverage, []) == verdict
