"""Resolved shared parents retain the choice and timestamp, not only colour. [daveey]"""
from copy import deepcopy

import pytest

from hermes_cli import kanban_db as kb
from hermes_session_state_collect import collect
from hermes_session_state_panel import reduce_panel
from hermes_session_state_panel_inputs import panel_bundle
from tests.session_state.test_session_state_unified import _blocked


@pytest.mark.parametrize('wire', [False, True])
@pytest.mark.parametrize('label,action,expected', [('Small', 'answer', 'Small'),
                                                ('', 'archive', 'archive'), ('', '', 'resolved')])
def test_shared_resolution_copy(db, board, clock, wire, label, action, expected):
    inputs, key = _blocked(db, board)
    parent = inputs['dependency_graph']['rows'][key]['id']
    board.execute('UPDATE tasks SET session_id=NULL WHERE id=?', (parent,))
    for title in ('First dependent', 'Second dependent'):
        child = kb.create_task(board, title=title, assignee='worker', session_id='chat')
        board.execute('INSERT INTO task_links(parent_id,child_id) VALUES (?,?)', (parent, child))
    board.commit()
    fresh = collect(db, 'chat')
    fresh['requests'] = deepcopy(inputs['requests'])
    resolution = dict(request_id='request-one', card=key,
                      episode=fresh['dependency_graph']['episodes'][key], delivery='committed',
                      action=action, label=label, at=clock.now - 60, by='you')
    bundle = panel_bundle(fresh, now=clock.now, resolutions=[resolution])
    panel = reduce_panel(bundle, now=clock.now, wire=wire)
    assert len(panel['groups']) == 1
    group = panel['groups'][0]
    assert group['section'] == 'waiting'
    assert group['wait_kind'] == 'agent'
    if wire:
        assert group['detail'] == f'unblocked by you · {expected}'
        assert group['clock_text']['detail'] == [f'unblocked by you · {expected} · ',
                                                {'format': 'ago', 'timestamp': clock.now - 60}]
    else:
        assert group['detail'] == f'unblocked by you · {expected} · 1 min ago'
