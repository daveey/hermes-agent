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
