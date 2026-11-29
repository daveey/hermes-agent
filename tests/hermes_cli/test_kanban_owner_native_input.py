"""Native Desktop owner input uses a fresh authenticated RPC, not a worker-local state.db."""
import json
import time

import pytest

from tests.agent import test_origin_managed_custody as managed_tests
from tests.hermes_cli import test_kanban_release as release_tests
from tests.hermes_cli import test_kanban_scope_renewal as scope_tests
from hermes_cli import kanban_db as kb
from tools import kanban_release_tools as tool

worker = managed_tests.worker
managed = managed_tests.managed
board = release_tests.board


def _admission(worker, text, extra=None):
    from hermes_state_runtime import admit_session_input
    row = admit_session_input(worker.db, epoch=worker.authority.epoch, principal_id='human',
        session_id='owned', request_id='desktop-input', payload={'text': text, **(extra or {})})
    # Fixture models the already adopted worker's current started admission.
    # Production admission/claim is separately covered by canonical gateway tests.
    worker.db._write_sql("UPDATE session_admissions SET status='started',generation=0 WHERE admission_id=?", (row['admission_id'],))
    return row


@pytest.mark.parametrize('extra,allowed', [({}, True), ({'finite': True}, False),
    ({'local_automation_v1': {'kind': 'notice'}}, False),
    ({'cli_turn_v1': {'turn_author': {'is_bot': True}}}, False),
    ({'display_v1': {'kind': 'kanban_notice'}}, False)])
def test_managed_tool_release_bound_to_admitted_viewer_input(managed, board, monkeypatch, extra, allowed):
    from hermes_constants import get_hermes_home
    from tools.process_registry_ownership import capture_canonical_scope
    from hermes_cli.kanban_db_sync import uuid7
    tid = release_tests.spend_stopped(board)
    scope_tests.link(board, tid, session='owned', gateway='here')
    monkeypatch.setenv('HERMES_KANBAN_DB', board.execute('PRAGMA database_list').fetchone()[2])
    text, uid = f'release {tid}', uuid7()
    _admission(managed, text, extra)
    managed.db.append_message('owned', 'user', text, message_uid=uid, timestamp=time.time())
    agent = managed_tests._agent(managed.store)
    monkeypatch.setattr('agent.subagent_lifecycle.get_active_subagent_parent', lambda: agent)
    # No legacy _input_origin stamp: the native owner, not the worker, classifies the admission.
    assert not getattr(agent, '_input_origin', '')

    def inside():
        agent._current_turn_id = 'native-owner-input'
        capture_canonical_scope(agent, {'content': text, 'message_uid': uid})
        return json.loads(tool.handle({'task_id': tid}))

    out = managed_tests._turn(agent, monkeypatch, inside)
    assert out['ok'] == allowed, (out, get_hermes_home())
    assert kb.get_task(board, tid).status == ('ready' if allowed else 'triage')
    if allowed:
        assert out['release_receipt']['actor_kind'] == 'agent'
        assert out['release_receipt']['owner_message']['directive'] == text


def test_native_input_observation_revoked_by_newer_queued_user(managed):
    from hermes_state_runtime import admit_session_input
    from hermes_cli.kanban_db_sync import uuid7
    text = 'release t_0123456789abcdef'
    _admission(managed, text)
    managed.db.append_message('owned', 'user', text, message_uid=uuid7())
    assert managed.store.try_acquire_session_turn_lease('owned', 'holder')
    assert managed.store.native_origin_observation('owned', 'holder').get('owner_input')
    admit_session_input(managed.db, epoch=managed.authority.epoch, principal_id='human',
        session_id='owned', request_id='new-input', payload={'text': 'actually wait'})
    assert not managed.store.native_origin_observation('owned', 'holder').get('owner_input')
