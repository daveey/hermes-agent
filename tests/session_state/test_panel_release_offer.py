"""Stamped human-only offers retain their native buttons across board freshness gaps."""
from copy import deepcopy

import pytest

from hermes_session_state_panel import reduce_panel
from tests.session_state.test_panel_port import NOW, bundle, card


def offer():
    return {
        'requestId': 'release-request', 'revision': 1, 'state': 'open',
        'release_binding_current': True,
        'owner': {'gatewayId': 'fixture-gateway', 'profile': 'default', 'storedSessionId': 'owner-chat'},
        'scope': {'complete': True, 'markdown': 'Reviewer allowance exhausted; Release = ten more runs.',
                  'sourceRefs': [{'type': 'kanban', 'id': 't_abc', 'gatewayId': 'fixture-gateway',
                                  'profile': 'default', 'board': 'default'}]},
        'choices': [{'id': 'card-0', 'label': 'Release', 'effect': 'answer'},
                    {'id': 'card-1', 'label': "Don't", 'effect': 'answer'}],
    }


@pytest.mark.parametrize('gap', ['stale', 'partial_source_unknown'])
@pytest.mark.parametrize('status', ['triage', 'blocked', 'unknown'])
def test_current_release_binding_projects_before_unknown_board(gap, status):
    request = offer()
    inputs = {**bundle(card(status=status, **{gap: True})), 'requests': [request]}
    before = deepcopy(inputs)
    model = reduce_panel(inputs, now=NOW, wire=True)
    assert not model['sections']['waiting']
    ask = model['sections']['needs_you'][0]
    assert ask['request_id'] == request['requestId']
    assert ask['request_revision'] == request['revision']
    assert [o['choice_id'] for o in ask['options']] == ['card-0', 'card-1']
    action = next(a for a in ask['actions'] if a['kind'] == 'decide')
    assert action['owner'] == request['owner']
    assert action['admission']['scope_complete'] is True
    assert inputs == before


@pytest.mark.parametrize('invalid', ['unbound', 'resolved', 'withdrawn', 'foreign-gateway',
                                     'foreign-profile', 'foreign-board', 'foreign-card', 'running', 'done'])
def test_unverified_or_obsolete_release_binding_cannot_override_board(invalid):
    request = offer()
    row = card(status='triage', stale=True)
    if invalid == 'unbound':
        request.pop('release_binding_current')
    elif invalid == 'resolved':
        request['resolution'] = {'operationId': 'already-clicked'}
    elif invalid == 'withdrawn':
        request['state'] = 'withdrawn'
    elif invalid.startswith('foreign-'):
        field = {'foreign-gateway': 'gatewayId', 'foreign-profile': 'profile',
                 'foreign-board': 'board', 'foreign-card': 'id'}[invalid]
        request['scope']['sourceRefs'][0][field] = 'elsewhere'
    else:
        row.update(status=invalid, stale=False)
    model = reduce_panel({**bundle(row), 'requests': [request]}, now=NOW, wire=True)
    assert not any(r.get('id') == 't_abc' for r in model['sections']['needs_you'])


@pytest.mark.parametrize('status', ['blocked', 'triage'])
def test_fresh_offer_precedes_plain_request_without_duplicate(status):
    row = card(status=status, block_kind='needs_input', human_request={
        'action': 'Release?', 'why_human': 'Only you can release.', 'interaction': 'approval',
        'evidence': 'allowance exhausted', 'scope': 'Release = ten more runs.'})
    plain = {**offer(), 'requestId': 'plain-request', 'release_binding_current': False}
    model = reduce_panel({**bundle(row), 'requests': [plain, offer()]}, now=NOW, wire=True)
    asks = model['sections']['needs_you']
    bound = [v for v in asks if v.get('request_id') == 'release-request']
    assert len(bound) == 1
    assert bound[0]['id'] == 't_abc'
    assert not any(v.get('id') == 't_abc' and v.get('request_id') == 'plain-request' for v in asks)


@pytest.mark.parametrize('offer_first', [False, True])
def test_bound_offer_matches_any_linked_root(offer_first):
    bound = card(status='triage', stale=True)
    other = card(id='t_other', status='running')
    rows = [bound, other] if offer_first else [other, bound]
    model = reduce_panel({**bundle(bound), 'tasks': rows, 'requests': [offer()]}, now=NOW, wire=True)
    asks = model['sections']['needs_you']
    assert len(asks) == 1
    assert asks[0]['id'] == 't_abc'
    assert asks[0]['source'] == 'card'
    assert asks[0]['request_id'] == 'release-request'
    assert any(a['kind'] == 'decide' for a in asks[0]['actions'])


@pytest.mark.parametrize('flag', [1, 'true'])
def test_binding_flag_requires_boolean_true(flag):
    model = reduce_panel({**bundle(card(status='triage', stale=True)),
                          'requests': [{**offer(), 'release_binding_current': flag}]}, now=NOW, wire=True)
    assert not model['sections']['needs_you']
    assert 'status unknown' in model['sections']['waiting'][0]['detail']


def test_committed_row_resolution_precedes_current_offer():
    row = card(status='triage', stale=True, resolution={
        'request_id': 'release-request', 'label': 'Release', 'at': NOW - 5})
    model = reduce_panel({**bundle(row), 'requests': [offer()]}, now=NOW, wire=True)
    assert not model['sections']['needs_you']
    assert 'unblocked by you' in model['sections']['waiting'][0]['detail']


def test_stale_closure_offer_remains_visible_as_unlinked_question():
    row = card(status='triage', stale=True, gateway='fixture-gateway', profile='default')
    model = reduce_panel({**bundle(card(id='t_top')), 'closure': [row],
                          'requests': [offer()]}, now=NOW, wire=True)
    asks = model['sections']['needs_you']
    assert len(asks) == 1
    assert asks[0]['request_id'] == 'release-request'
    assert asks[0]['source'] == 'question'
    assert any(a['kind'] == 'decide' for a in asks[0]['actions'])
    assert model['header']['state'] == 'needs-you'
