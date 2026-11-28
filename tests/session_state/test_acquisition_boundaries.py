"""Acquisition boundaries: providers, graph execution scope and runtime rows. [daveey]"""
import pytest

import hermes_session_state_execution as execution
from hermes_session_state_reducer import _next_change, _session
from hermes_session_state_requests import _READERS, register_request_provider
from hermes_session_state_runtime import _children, _processes, settle_process_history


@pytest.mark.parametrize('name, reader', [
    (None, lambda context: []), ('', lambda context: []), ('  ', lambda context: []), ('test', None)])
def test_request_provider_registration_is_validated(tmp_path, monkeypatch, name, reader):
    monkeypatch.setenv('HERMES_HOME', str(tmp_path))
    before = dict(_READERS)
    try:
        with pytest.raises(ValueError):
            register_request_provider(name, reader)
        assert _READERS == before
    finally:
        _READERS.clear()
        _READERS.update(before)


@pytest.fixture
def seams(monkeypatch):
    import hermes_cli.kanban_primary_execution as primary
    import hermes_cli.kanban_session_acquisition as acquisition

    calls = {'enrich': [], 'attach': [], 'cards': []}
    monkeypatch.setattr(acquisition, 'enrich_session_tasks',
                        lambda live, path, local, **kw: calls['enrich'].append(sorted(local)))
    monkeypatch.setattr(primary, 'attach', lambda replica, selected, **kw: calls['attach'].append(
        (sorted(selected), kw['gateway'], kw['profile'])))
    monkeypatch.setattr(execution, 'add_cards', lambda rows, **kw: calls['cards'].append(
        (sorted(r['id'] for r in rows), kw['gateway'], kw['profile'])))
    return calls


def _attach(rows, *, live, replica):
    execution.attach_graph_execution(
        {r['id']: r for r in rows}, board='default', path='board.db', gateway='local',
        profile='default', live=live, replica=replica, now=1000)


def test_execution_is_acquired_only_for_trusted_rows_of_this_board(seams):
    rows = [
        {'id': 'local', 'board': 'default'},
        {'id': 'foreign', 'board': 'other'},
        {'id': 'partial', 'board': 'default', 'partial_source_unknown': True},
        {'id': 'named', 'board': 'default', 'gateway': 'remote', 'profile': 'ops', 'owner_profile': 'stale'},
        {'id': 'owned', 'board': 'default', 'gateway': 'remote', 'owner_profile': 'lab'},
        {'id': 'bare', 'board': 'default', 'gateway': 'remote'},
    ]
    _attach(rows, live=object(), replica=object())
    assert seams['enrich'] == [['local']]
    assert sorted(seams['attach']) == [
        (['bare'], 'remote', 'default'), (['named'], 'remote', 'ops'), (['owned'], 'remote', 'lab')]
    assert sorted(seams['cards']) == [
        (['bare'], 'remote', 'default'), (['local'], 'local', 'default'),
        (['named'], 'remote', 'ops'), (['owned'], 'remote', 'lab')]
    assert [r.get('remote') for r in rows] == [None, None, None, True, True, True]


def test_missing_snapshot_or_rows_acquire_nothing_from_that_source(seams):
    _attach([{'id': 'local', 'board': 'default'}], live=None, replica=None)
    assert seams == {'enrich': [], 'attach': [], 'cards': []}
    _attach([{'id': 'far', 'board': 'default', 'gateway': 'remote'}], live=object(), replica=None)
    # Without a replica there is no run evidence, but the row still gets its explicit observation.
    assert seams == {'enrich': [], 'attach': [], 'cards': [(['far'], 'remote', 'default')]}


def test_unqualified_board_path_has_no_owner_profile():
    from hermes_cli.kanban_execution_observations import board_owner_profile

    assert board_owner_profile(None) is None


@pytest.mark.parametrize('turn, reason, mode', [
    ({'state': 'failed', 'generation': 1}, 'linked_work_open', 'failed'),
    ({'state': 'completed', 'generation': 1}, 'turn_failed', 'failed'),
    ({'state': 'failed', 'generation': 2}, 'turn_failed', 'idle'),
])
def test_session_mode_failed_needs_own_failed_evidence(turn, reason, mode):
    assert _session({'reason': reason}, {'turn': turn, 'generation': 1}).mode == mode


@pytest.mark.parametrize('turn, items, mode', [
    ({'state': 'running', 'generation': 1}, [], 'running'),
    ({'state': 'running', 'generation': 2}, [], 'idle'),
    ({'state': 'completed', 'generation': 1}, [{'id': 'process:proc', 'state': 'running'}], 'running'),
    ({'state': 'completed', 'generation': 1}, [{'id': 'process:proc', 'state': 'failed'}], 'idle'),
])
def test_session_mode_running_needs_own_turn_or_live_work(turn, items, mode):
    parts = {'turn': turn, 'generation': 1}
    assert _session({'reason': 'work_settled'}, {**parts, 'processes': items}).mode == mode
    assert _session({'reason': 'work_settled'}, {**parts, 'subagents': items}).mode == mode


def test_observation_without_an_expiry_arms_no_timer(monkeypatch):
    import hermes_cli.execution_observations as observations

    monkeypatch.setattr(observations, 'project', lambda value, *, now: {
        'state': 'unknown', 'age_seconds': 1, 'valid_until': None})
    assert _next_change({}, [{'execution_observations': [{'observed_at': 990}]}], 1000) is None


def test_untitled_child_has_a_readable_title(db):
    db.create_session('child', source='subagent', parent_session_id='chat')
    db._write_rowcount("UPDATE sessions SET title=NULL WHERE id='child'")
    parts = {'identity': {'gateway': 'local', 'profile': 'default'}, 'ids': ['chat']}
    assert [r['title'] for r in _children(db, parts, 1000)] == ['Sub-agent']


def test_only_identified_process_observations_become_process_rows(db, monkeypatch):
    from hermes_cli import process_session_activity as activity

    identity = {'kind': 'process', 'work_id': 'proc', 'gateway': 'local', 'profile': 'default'}
    observation = {'identity': identity, 'state': 'running'}

    def annotate(sessions):
        sessions[0]['background_processes'] = [{'id': 'proc', 'command': 'make'}]
        sessions[0]['execution_observations'] = [
            {'identity': {**identity, 'kind': 'card'}}, {'state': 'running'}, observation]

    monkeypatch.setattr(activity, 'annotate_background_activity', annotate)
    parts = {'identity': {'gateway': 'local', 'profile': 'default'}, 'ids': ['chat'],
             'processes': [{'id': 'process:proc', 'state': 'running'}]}
    assert _processes(db, parts) == [{'id': 'proc', 'work_id': 'proc', 'title': 'make', 'gateway': 'local',
                                      'profile': 'default', 'execution_observations': [observation]}]


def test_handled_process_exit_does_not_retire_a_same_named_child():
    child = {'kind': 'subagent', 'id': 'proc', 'detail': 'failed'}
    process = {'kind': 'process', 'id': 'proc', 'detail': 'failed'}
    panel = {'sections': {'stuck': [child, process], 'done': []}}
    settle_process_history({'processes': [{'id': 'process:proc', 'state': 'failed'}]}, panel, [])
    assert panel['sections']['stuck'] == [child]
    assert panel['sections']['done'] == [process]
    assert 'handled by a successful later turn' in process['detail']


def test_running_process_row_is_not_retired_as_a_handled_exit():
    live = {'kind': 'process', 'id': 'proc', 'detail': 'quiet'}
    panel = {'sections': {'stuck': [live], 'done': []}}
    settle_process_history({'processes': [{'id': 'process:proc', 'state': 'running'}]}, panel, [])
    assert panel['sections'] == {'stuck': [live], 'done': []}
    assert live['detail'] == 'quiet'
