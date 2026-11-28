"""P2 contracts: every surface consumes the same classified state. [daveey]"""
from __future__ import annotations

import copy
import time

import pytest

import hermes_session_state_reducer as reducer
from hermes_cli import kanban_db as kb
from hermes_session_state_collect import collect
from tests.session_state.conftest import HUMAN_REQUEST


def _blocked(db, board):
    task = kb.create_task(board, title="Deploy", assignee="worker", session_id="chat")
    assert kb.block_task(board, task, kind="needs_input", human_request=HUMAN_REQUEST)
    inputs = collect(db, "chat")
    identity = inputs['parts']['identity']
    inputs['requests'] = [{'requestId': 'request-one', 'revision': 1, 'state': 'open',
        'owner': {'gatewayId': identity['gateway'], 'profile': identity['profile'], 'storedSessionId': 'chat'},
        'aliases': [{'type': 'kanban', 'id': task, 'board': 'default',
                     'gatewayId': identity['gateway'], 'profile': identity['profile']}],
        'choices': [{'id': 'yes', 'label': 'A: Ship it'}, {'id': 'no', 'label': 'B: Hold'}]}]
    return inputs, f"default/{task}"


def test_current_resolution_clears_header_stripe_as_well_as_card(db, board):
    inputs, key = _blocked(db, board)
    now = time.time()
    resolution = {
        "request_id": "request-one", "card": key, "episode": inputs["dependency_graph"]["episodes"][key],
        "action": "answer", "choice_id": "yes", "label": "Ship it", "by": "you", "at": now,
        "delivery": "committed",
    }
    before = reducer.reduce(inputs, now=now).to_dict()
    assert before["cards"][key]["red"]
    after = reducer.reduce(inputs, now=now, resolutions=[resolution]).to_dict()
    assert not after["cards"][key]["red"]
    assert after["asks"] == []
    assert after["header"]["status"] == "waiting"
    assert after["header"]["stripe"] not in {"stuck", "blocked", "attention"}
    assert "unblocked by you" in after["cards"][key]["detail"]
    assert after["resolutions"] == [resolution]


@pytest.mark.parametrize('change', ['request', 'episode', 'delivery', 'owner', 'sibling'])
def test_resolution_cannot_clear_a_different_request_or_episode(db, board, change):
    inputs, key = _blocked(db, board)
    now = time.time()
    resolution = {'request_id': 'request-one', 'card': key,
        'episode': inputs['dependency_graph']['episodes'][key], 'action': 'answer',
        'choice_id': 'yes', 'label': 'Ship it', 'by': 'you', 'at': now, 'delivery': 'committed'}
    mutations = {
        'request': lambda: resolution.update(request_id='older-request'),
        'episode': lambda: inputs['dependency_graph']['episodes'].update({key: 'evt:new-block'}),
        'delivery': lambda: resolution.update(delivery='failed'),
        'owner': lambda: resolution.update(card='foreign/' + key),
        'sibling': lambda: inputs['requests'].append({**copy.deepcopy(inputs['requests'][0]),
                                                    'requestId': 'another-request'}),
    }
    mutations[change]()
    result = reducer.reduce(inputs, now=now, resolutions=[resolution]).to_dict()
    assert result['cards'][key]['red']
    assert result['header']['status'] == 'needs_you'
    assert result['header']['stripe'] == 'stuck'
    assert result['asks']
    if change == 'sibling':
        assert [ask['id'] for ask in result['asks']] == ['another-request']
        second = {**resolution, 'request_id': 'another-request', 'label': 'Hold'}
        settled = reducer.reduce(inputs, now=now, resolutions=[resolution, second]).to_dict()
        assert not settled['cards'][key]['red']
        assert settled['asks'] == []
        assert 'Hold' in settled['cards'][key]['detail']


@pytest.mark.parametrize("kind", ["ci", "clock", "deploy"])
def test_stale_wait_retains_colour_category_without_live_authority(db, board, kind):
    inputs, key = _blocked(db, board)
    row = inputs["dependency_graph"]["rows"][key]
    row.update(status="scheduled", block_kind="time", human_request=None, stale=True,
               wait={"wait_kind": kind, "wait_state": "external_unknown", "waiting_on": kind})
    inputs["parts"]["card_rows"] = [copy.deepcopy(row)]
    result = reducer.reduce(inputs, now=time.time()).to_dict()
    card = result["cards"][key]
    assert card["blocked_on"] == "unknown" and not card["red"]
    assert card.get("wait_kind") is None
    assert card.get("last_wait_kind") == kind
    assert "last known" in card["detail"]
    assert result["header"]["stripe"] not in {"done", "stuck"}


@pytest.mark.parametrize('status', ['running', 'review'])
def test_stale_execution_retains_agent_category_without_authority(db, board, status):
    inputs, key = _blocked(db, board)
    inputs['requests'] = []
    inputs['dependency_graph']['rows'][key].update(
        status=status, block_kind=None, human_request=None, stale=True)
    result = reducer.reduce(inputs, now=time.time()).to_dict()
    card = result['cards'][key]
    assert card['blocked_on'] == 'unknown' and not card['red']
    assert card.get('wait_kind') is None
    assert card.get('last_wait_kind') == 'agent'
    assert f'last known: {status}' in card['detail']


def test_reducer_does_not_consult_an_independent_legacy_classifier(db, board, monkeypatch):
    inputs, _ = _blocked(db, board)
    import hermes_state_session_status as legacy

    def forbidden(*args, **kwargs):
        pytest.fail("v2 invoked a second status classifier")

    monkeypatch.setattr(legacy, "reduce_status", forbidden)
    result = reducer.reduce(inputs, now=time.time()).to_dict()
    assert result["header"]["status"] == "needs_you"


def test_reduction_does_not_open_stores_or_read_wall_clock(db, board, monkeypatch):
    inputs, key = _blocked(db, board)
    now = time.time()
    frozen = copy.deepcopy(inputs)
    # Warm imports before installing the I/O tripwire. This tests reduction, not
    # Python's module loader, and does not stub any classification decisions.
    expected = reducer.reduce(inputs, now=now).to_dict()
    import builtins
    import io
    import sqlite3

    def forbidden(*args, **kwargs):
        pytest.fail("pure reduction attempted I/O or an implicit wall-clock read")

    with monkeypatch.context() as guard:
        guard.setattr(builtins, "open", forbidden)
        guard.setattr(io, "open", forbidden)
        guard.setattr(sqlite3, "connect", forbidden)
        guard.setattr(time, "time", forbidden)
        actual = reducer.reduce(inputs, now=now).to_dict()
    assert actual == expected and inputs == frozen
    assert actual["cards"][key]["red"]
