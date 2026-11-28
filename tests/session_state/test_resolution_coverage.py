"""Resolution coverage and inherited human attention contracts. [daveey]"""
import time

import pytest

from hermes_cli import kanban_db as kb
from hermes_session_state_collect import collect
from hermes_session_state_panel_helpers import human_owned
from hermes_session_state_panel_inputs import panel_bundle
from hermes_session_state_reducer import reduce
from tests.session_state.test_session_state_unified import _blocked


def _answer(inputs, key):
    return {'request_id': 'request-one', 'card': key,
            'episode': inputs['dependency_graph']['episodes'][key], 'action': 'answer',
            'choice_id': 'yes', 'label': 'Ship it', 'by': 'you', 'at': time.time(),
            'delivery': 'committed'}


def test_unknown_requests_do_not_certify_no_outstanding_sibling(db, board):
    inputs, key = _blocked(db, board)
    answer = _answer(inputs, key)
    inputs['requests'] = []
    inputs['errors']['requests:user-steps'] = 'unreadable'
    result = reduce(inputs, now=time.time(), resolutions=[answer]).to_dict()
    assert 'unblocked by you' not in result['cards'][key]['detail']
    assert result['sources']['requests:user-steps']['coverage'] == 'unknown'
    inputs['errors'].clear()
    recovered = reduce(inputs, now=time.time(), resolutions=[answer]).to_dict()
    assert 'unblocked by you' in recovered['cards'][key]['detail']


@pytest.mark.parametrize('off_list', [False, True])
def test_resolved_parent_does_not_keep_child_waiting_for_you(db, board, off_list):
    inputs, key = _blocked(db, board)
    parent = key.split('/')[-1]
    sid = 'child-chat' if off_list else 'chat'
    if off_list:
        db.create_session(session_id=sid, source='cli', model='test')
    child = kb.create_task(board, title='Dependent work', assignee='worker', session_id=sid, parents=[parent])
    kb.create_task(board, title='Other dependent', assignee='worker', session_id=sid, parents=[parent])
    captured = collect(db, sid)
    captured['requests'] = inputs['requests']
    answer = _answer(captured, key)
    assert human_owned(captured['dependency_graph']['rows'][key])
    bundle = panel_bundle(captured, now=time.time(), resolutions=[answer])
    resolved_parent = next(row for row in bundle['tasks'] + bundle['closure'] if row['id'] == parent)
    assert not human_owned(resolved_parent)
    result = reduce(captured, now=time.time(), resolutions=[answer]).to_dict()
    assert not result['cards'][key]['red']
    own = result['cards']['default/' + child]
    assert own['blocked_on'] != 'human', own
    assert 'your check' not in own['detail'], own
    assert 'unblocked by you' in own['detail'], own
    assert result['asks'] == []
    if off_list:
        assert result['groups']
        assert all(group['section'] == 'waiting' for group in result['groups'])
        assert all('unblocked by you' in group['detail'] for group in result['groups'])
