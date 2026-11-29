"""An update must park an unstarted gateway waiter without stealing the writer's lease."""
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from agent.turn_facade_lease import admit_durable_turn_lease
from agent.update_pause_cancel import BEFORE_TURN_ATTR, UNSTARTED_KEY
from hermes_state import SessionDB


@pytest.mark.parametrize('gate_kind', ['claim', 'boundary'])
def test_update_arriving_during_live_foreign_lease_wait(tmp_path, gate_kind):
    db = SessionDB(tmp_path / 'state.db')
    writer = SessionDB(tmp_path / 'state.db')
    sid, holder = 'session', 'foreign-writer'
    assert writer.acquire_session_turn_lease(sid, holder)
    asked = []

    def gate():
        asked.append(1)
        return 'core_update_pause' if len(asked) > 1 else None

    agent = SimpleNamespace(_session_db=db, _persist_disabled=False, _interrupt_requested=False,
                            _emit_status=lambda *_: None, session_id=sid, platform='local')
    setattr(agent, BEFORE_TURN_ATTR if gate_kind == 'claim' else 'step_boundary_pause', gate)
    try:
        # The gate changes after the first contended poll (default cadence 1s).
        with patch('agent.turn_facade_lease.LEASE_WAIT_SECONDS', 3.0):
            admission = admit_durable_turn_lease(
                agent, session_id=sid, relay_turn_id='test-turn',
                task_context={'platform': 'local', 'session_id': sid}, conversation_history=[])
        result = admission.early_result
        assert result.get('paused_for_update') == 'core_update_pause'
        assert result[UNSTARTED_KEY] is True

        assert result['messages'] == []
        assert admission.lease is None
        assert writer.session_turn_lease_owner(sid)['holder'] == holder
        assert writer.get_messages(sid) == []
    finally:
        writer.release_session_turn_lease(sid, holder)
        writer.close()
        db.close()


@pytest.mark.parametrize('mode', ['none', 'open', 'error', 'stop', 'steer'])
def test_wait_pause_controls(tmp_path, mode):
    from agent.update_pause_cancel import pause_during_lease_wait
    from gateway.session_update_pause_hook import boundary_hook
    from hermes_cli import admission_fence

    agent = SimpleNamespace(_interrupt_requested=mode == 'stop',
                            _pending_steer='new input' if mode == 'steer' else None)
    if mode == 'error':
        def broken():
            raise OSError('unreadable fence')
        setattr(agent, BEFORE_TURN_ATTR, broken)
    elif mode != 'none':
        agent.step_boundary_pause = boundary_hook(agent, tmp_path)
    with patch.object(admission_fence, 'pause_requested', return_value=mode != 'open'):
        assert pause_during_lease_wait(agent, []) is None


def test_facade_yield_keeps_unprocessed_input_out_of_foreign_transcript(tmp_path):
    from tests.agent.test_step_boundary_pause import _make_agent
    from tests.agent.test_update_yield_before_turn import _run, HISTORY

    agent = _make_agent([])
    db = SessionDB(tmp_path / 'state.db')
    agent._session_db = db
    agent._persist_disabled = False
    agent.platform = 'local'
    agent.session_id = 'foreign-busy'
    assert db.acquire_session_turn_lease(agent.session_id, 'writer')
    setattr(agent, BEFORE_TURN_ATTR, lambda: 'core_update_pause')
    try:
        result = _run(agent, [])
        assert result[UNSTARTED_KEY] is True
        assert result['messages'] == HISTORY
        agent.client.chat.completions.create.assert_not_called()
        assert db.session_turn_lease_owner(agent.session_id)['holder'] == 'writer'
    finally:
        db.release_session_turn_lease(agent.session_id, 'writer')
        db.close()
