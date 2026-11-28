"""Chosen v2 semantics for every P0 scenario through real collector/store. [daveey]"""
import json

import pytest

from tests.session_state.p0_semantic_board import DATA, prepare, projection, trace

# Expected answers are design choices, not generated from the implementation.
EXPECTED = {
    # Missing executor authority is neutral, not a live waiting stripe.
    'running_card': ('waiting', 'none', 'waiting', 'unknown', False),
    'human_brief': ('needs_you', 'stuck', 'needs_you', 'human', True),
    'human_no_brief': ('needs_you', 'stuck', 'needs_you', 'human', True),
    # The named producer is external; the header projects the same wait row.
    'waiting_card': ('waiting', 'external', 'waiting', 'card', False),
    'waiting_ci': ('waiting', 'external', 'waiting', 'ci', False),
    # P0 supplies a window description but no due timestamp: do not invent an ETA.
    'waiting_clock': ('waiting', 'waiting', 'waiting', 'agent', False),
    'waiting_deploy': ('waiting', 'external', 'waiting', 'deploy', False),
    'triage_599': ('waiting', 'waiting', 'waiting', 'agent', False),
    'triage_600': ('waiting', 'waiting', 'waiting', 'agent', False),
    'triage_601': ('stuck', 'stuck', 'stuck', 'agent', True),
    'stale_replica': ('waiting', 'none', 'waiting', 'unknown', False),
    # Ready lifecycle alone does not prove that worker capacity is the blocker.
    'unblocked_after_block': ('waiting', 'none', 'ready', 'unknown', False),
    'reblocked': ('needs_you', 'stuck', 'needs_you', 'human', True),
    'done': ('done', 'done', 'done', None, False),
    'subagent_running': ('running', 'waiting', 'running', None, False),
    'process_running': ('waiting', 'none', 'waiting', None, False),
    'turn_failed': ('attention', 'attention', None, None, False),
}


def test_manifest_coverage():
    ids = [case['id'] for case in DATA['scenarios']]
    assert len(ids) == len(set(ids)) == 17
    assert set(EXPECTED) == set(ids)


@pytest.mark.parametrize('case', DATA['scenarios'], ids=lambda case: case['id'])
def test_real_board_v2_semantic_answer(case, db, board, store, clock, registry, kanban_root,
                                      monkeypatch, tmp_path, record_property):
    sid, replica, dispose = prepare(case, db, board, store, clock, registry, kanban_root, monkeypatch)
    try:
        state = store.recompute(sid)
        assert store.get(sid) == state
        record = {'scenario': case['id'], **trace(db, board, sid, state, replica)}
        (tmp_path / 'p0-trace.json').write_text(json.dumps(record, default=list, indent=2))
        record_property('p0_trace', json.dumps(record, default=list))
        print('P0_SEMANTIC ' + json.dumps({'id': case['id'], 'projection': projection(state)}, sort_keys=True))
        status, stripe, section, blocked, red = EXPECTED[case['id']]
        assert state['header']['status'] == status, projection(state)
        assert state['header']['stripe'] == stripe, projection(state)
        if case.get('card'):
            linked = [card for card in state['cards'].values() if card['linked']]
            assert len(linked) == 1, projection(state)
            card = linked[0]
            assert (card['section'], card['blocked_on'], card['red']) == (section, blocked, red), projection(state)
        if section:
            assert state['sections'][section], projection(state)
        assert state['header']['counts'] == {s: int(s == section) for s in state['sections']}
        expected_kind = {'waiting_card': 'card', 'waiting_ci': 'ci', 'waiting_deploy': 'deploy',
                         'triage_599': 'agent', 'triage_600': 'agent', 'triage_601': 'agent'}.get(case['id'])
        expected_last = 'agent' if case['id'] == 'stale_replica' else None
        expected_colour = {'needs_you': 'red', 'stuck': 'red', 'done': 'green', 'attention': 'amber'}.get(status, 'blue')
        if expected_kind in ('ci', 'deploy'):
            expected_colour = {'ci': 'light_blue', 'deploy': 'purple'}[expected_kind]
        assert state['header']['colour'] == expected_colour
        pips = [] if section is None else [{'section': section, 'count': 1}]
        if expected_kind and section == 'waiting':
            pips[0]['wait_kind'] = expected_kind
        if expected_last:
            pips[0]['last_wait_kind'] = expected_last
        if case['id'] == 'triage_601':
            pips[0]['attention'] = 'triage_overdue'
        assert state['header']['pips'] == pips
        if case.get('card'):
            assert card['wait_kind'] == expected_kind
            assert card['last_wait_kind'] == expected_last
            assert card['resolution'] is None
        assert len(state['asks']) == int(section == 'needs_you')
        if section == 'needs_you':
            ask = state['sections']['needs_you'][0]
            assert ask['request_id'] == 'p0-' + case['id']
            assert ask['request_revision'] == 1
            assert [o['choice_id'] for o in ask['options']] == ['small', 'broad']
            assert all(a['target']['gateway'] == DATA['identity']['gateway']
                       for a in ask['actions'] if a['kind'] == 'open_card')
        if case['id'] == 'waiting_card':
            parent_key = 'default/' + case['producer']['id']
            assert card['parents'] == [parent_key]
            assert state['cards'][parent_key]['linked'] is False
            assert state['cards'][parent_key]['blocked_on'] == 'unknown'
        assert store.recompute(sid)['rev'] == state['rev']
    finally:
        dispose()
