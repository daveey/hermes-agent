from unittest.mock import MagicMock, patch
import pytest
from agent.update_checkpoint.cut import PostToolCheckpointReady
from agent.update_checkpoint.managed import ManagedCheckpoint
from agent import managed_worker as mw
from tests.agent import test_update_checkpoint_driver as d
from tests.agent.test_update_checkpoint_pause_resume import FakeCP, original_with_owner, run_original, REQUEST

IDENT = {'session_id': 'same-original-session', 'admission_id': 'admission', 'holder': 'controller', 'epoch': 1, 'generation': 1}
FRAME = {'scope': {'session_id': 'same-original-session', 'epoch': 1, 'generation': 1}, 'text': 'ignored user text', 'route': 'r', 'policy': {}}

def test_replacement_through_facade():
    cp = FakeCP()
    agent, _owner = original_with_owner(cp)
    assert run_original(agent) == [1]
    repl = d.make_agent()
    repl.client.chat.completions.create.return_value = d.response(
        "Finished.\n<memory-context>\nprivate recalled content\n</memory-context>")
    spec = {'identity': IDENT, 'original_request': REQUEST, 'update_id': 'u', 'dispatch_id': 'd1'}
    mc = ManagedCheckpoint(repl, {**FRAME, 'update_checkpoint_v1': spec}, MagicMock(), cp)
    with patch('gateway.session_managed_worker.worker_turn_scope', create=True), \
         patch('gateway.session_kanban._worker_workspace') as ws, \
         patch("tools.calls.handle_function_call", side_effect=AssertionError("replay")):
        import contextlib
        ws.return_value = contextlib.nullcontext()
        with patch('gateway.session_managed_worker.worker_turn_scope', return_value=contextlib.nullcontext()):
            res = mw.run_checkpoint_turn(mc, repl, FRAME, [])
            assert res['final_response'] == 'Finished.'
            assert [m['content'] for m in res['messages'] if m['role']=='user'] == [REQUEST['text']]
            with pytest.raises(PostToolCheckpointReady):
                mw.run_checkpoint_turn(mc, repl, FRAME, [])
    assert cp.calls.count('claim-dispatch') == 1

def test_replacement_not_paused_is_silent():
    cp = FakeCP(); cp.phase = 'requested'
    repl = d.make_agent()
    spec = {'identity': IDENT, 'original_request': REQUEST, 'update_id': 'u', 'dispatch_id': 'd1'}
    mc = ManagedCheckpoint(repl, {**FRAME, 'update_checkpoint_v1': spec}, MagicMock(), cp)
    import contextlib
    with patch('gateway.session_kanban._worker_workspace', return_value=contextlib.nullcontext()), \
         patch('gateway.session_managed_worker.worker_turn_scope', return_value=contextlib.nullcontext()):
        with pytest.raises(PostToolCheckpointReady):
            mw.run_checkpoint_turn(mc, repl, FRAME, [])
    assert not repl.client.chat.completions.create.called
