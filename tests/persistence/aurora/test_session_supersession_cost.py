"""Session close must not fetch every historical subagent and its delegation route."""
from dataclasses import replace
from types import SimpleNamespace

from persistence.aurora._coordination import AuroraCoordination
from persistence.authority.subagents import SubagentState
from tests.persistence.aurora.test_typed_subagents import setup_store, write


def test_terminal_history_does_not_amplify_session_close_reads(tmp_path):
    cp, ledger = setup_store(tmp_path)
    routes = []

    def route(*, delegation_id):
        routes.append(delegation_id)
        return SimpleNamespace(parent_session_id='parent', origin_session='route', origin_ui_session_id='ui')

    store = AuroraCoordination(ledger._ctx, SimpleNamespace(get_delegation_route=route))
    for state in (SubagentState.COMPLETED, SubagentState.STOPPED, SubagentState.SUPERSEDED,
                  SubagentState.RUNNING, SubagentState.EXPIRED, SubagentState.RESUMABLE):
        value = write(state)
        document = {**value.document, 'unit_id': state.value, 'auto_promised': state == SubagentState.RESUMABLE}
        assert store.put_subagent(subagent_id=state.value, write=replace(value, document=document), expected=None)
    cp.calls.clear()

    assert store.supersede_subagents_for_session(note='closed', parent_session_id='parent') == 1
    assert routes == ['resumable']
    reads = [path for method, path, *_ in cp.calls if method == 'GET']
    assert reads == ['/v1/state/subagents']
    assert store.get_subagent(subagent_id='resumable').state == SubagentState.SUPERSEDED

def test_list_observation_conflict_rechecks_state_and_preserves_new_owner(tmp_path):
    cp, ledger = setup_store(tmp_path)
    route = SimpleNamespace(parent_session_id='parent', origin_session='route', origin_ui_session_id='ui')
    store = AuroraCoordination(ledger._ctx, SimpleNamespace(get_delegation_route=lambda **kw: route))
    value = write()
    assert store.put_subagent(subagent_id='child', write=replace(value,
        document={**value.document, 'unit_id': 'unit'}), expected=None)

    def move():
        cp.rows['child']['metadata'].update(owner_pid=99, owner_started_at=100, state='running')
        cp.rows['child']['metadata']['document']['auto_attempts'] = 7
        cp.rows['child']['status'] = 'running'

    cp.before_write = move
    cp.calls.clear()
    assert store.supersede_subagents_for_session(note='closed', parent_session_id='parent') == 0
    current = store.get_subagent(subagent_id='child')
    assert current.owner_pid == 99 and current.document['auto_attempts'] == 7
    assert current.state == SubagentState.RUNNING
    assert sum(method == 'PUT' for method, *_ in cp.calls) == 1


def test_list_observation_unknown_write_does_not_reread_or_retry(tmp_path):
    import pytest
    from persistence.core.errors import StoreUnavailable

    cp, ledger = setup_store(tmp_path)
    route = SimpleNamespace(parent_session_id='parent', origin_session='route', origin_ui_session_id='ui')
    store = AuroraCoordination(ledger._ctx, SimpleNamespace(get_delegation_route=lambda **kw: route))
    value = write()
    assert store.put_subagent(subagent_id='child', write=replace(value,
        document={**value.document, 'unit_id': 'unit'}), expected=None)

    def lost():
        raise StoreUnavailable('lost ACK')

    cp.before_write = lost
    cp.calls.clear()
    with pytest.raises(StoreUnavailable):
        store.supersede_subagents_for_session(note='closed', parent_session_id='parent')
    assert [method for method, *_ in cp.calls] == ['GET', 'PUT']