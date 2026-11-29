"""Canonical Desktop FIFO -> copied executor context -> real owner-release tool.

Only the model/TurnRunner body is replaced. Admissions, claim, execution context,
SQLite transcript, durable turn custody and the board/tool writer are real.
"""
import asyncio
import json
import threading
from types import SimpleNamespace

import pytest

from tests.gateway.test_model_switch_worker_composed import _owner
from tests.hermes_cli import test_kanban_release as release_tests
from tests.hermes_cli import test_kanban_scope_renewal as scope_tests
from tests.waiting import async_wait_until
from hermes_cli import kanban_db as kb
from hermes_state_runtime import get_session_admission
from tools import kanban_release_tools as tool

board = release_tests.board


@pytest.fixture
def local_owner(tmp_path, monkeypatch, board):
    import hermes_state
    from hermes_cli import kanban_origin

    monkeypatch.setenv('HERMES_HOME', str(tmp_path))
    monkeypatch.setattr(hermes_state, 'DEFAULT_DB_PATH', tmp_path / 'state.db')
    monkeypatch.setattr(kanban_origin, 'gateway_names', lambda: ('here', []))
    monkeypatch.delenv('HERMES_KANBAN_TASK', raising=False)
    monkeypatch.setattr('agent.turn_liveness.resolve_turn_liveness_settings', lambda cfg: (None, 1.0))
    monkeypatch.setenv('HERMES_KANBAN_DB', board.execute('PRAGMA database_list').fetchone()[2])
    harness = SimpleNamespace(results=[], entered=asyncio.Event(), proceed=asyncio.Event(),
                              before_tool=None, handler_thread=None)

    def execute(event):
        from agent.origin_turn_custody import scope
        from agent.turn_facade_lease import admit_durable_turn_lease
        from hermes_cli.kanban_db_sync import uuid7
        from tools.process_registry_ownership import capture_canonical_scope

        harness.handler_thread = threading.get_ident()
        agent = harness.agent
        admission = admit_durable_turn_lease(agent, session_id=agent.session_id,
            relay_turn_id=event.message_id, task_context={'platform': 'desktop', 'session_id': agent.session_id},
            conversation_history=[])
        lease = admission.lease
        assert lease is not None
        lease.start()
        try:
            uid = uuid7()
            harness.db.append_message(agent.session_id, 'user', event.text, message_uid=uid,
                                      turn_lease_holder=lease.holder)
            agent._current_turn_id = event.message_id
            capture_canonical_scope(agent, {'content': event.text, 'message_uid': uid})
            with scope(lease):
                return json.loads(tool.handle({'task_id': harness.tid}))
        finally:
            lease.stop_refresher()
            lease.join_threads()
            lease.release()

    async def handle(event):
        if event.text == 'hold the first turn':
            harness.entered.set()
            await harness.proceed.wait()
            return
        if harness.before_tool is not None:
            await harness.before_tool(event)
        harness.results.append(await asyncio.to_thread(execute, event))

    store, db, authority, connection, ref = _owner(tmp_path, monkeypatch, handle)
    authority.runner._peek_session_state = lambda key: None
    authority.runner.session_authority = authority
    agent = SimpleNamespace(_session_db=db, session_id=authority.physical_target(ref),
        _persist_disabled=False, _interrupt_requested=False, _emit_status=lambda *a: None,
        _touch_activity=lambda *a: None, _turn_author=None)
    # Deliberately absent: legacy _input_origin. Only the canonical admission can attest input.
    assert not getattr(agent, '_input_origin', '')
    monkeypatch.setattr('agent.subagent_lifecycle.get_active_subagent_parent', lambda: agent)
    tid = release_tests.spend_stopped(board)
    scope_tests.link(board, tid, session=agent.session_id, gateway='here')
    harness.__dict__.update(store=store, db=db, authority=authority, connection=connection,
                            ref=ref, agent=agent, tid=tid)
    yield harness
    store.close_all_db_handles()


async def _submit(h, text, request_id='desktop-release', **extra):
    if h.ref.session_id not in h.connection.subscriptions:
        h.connection.transport = SimpleNamespace(write=lambda frame: True, close=lambda: None)
        opened = await h.connection.dispatch({'id': 'open', 'method': 'session.resume',
            'params': {'session_id': h.ref.session_id}})
        assert 'result' in opened, opened
    reply = await h.connection.dispatch({'id': request_id, 'method': 'prompt.submit',
        'params': {'session_id': h.ref.session_id, 'input_id': request_id, 'text': text, **extra}})
    assert 'result' in reply, reply
    return SimpleNamespace(**reply['result'])


async def _settled(h, receipt):
    await async_wait_until(lambda: (get_session_admission(h.db,
        admission_id=receipt.admission_id) or {}).get('status') == 'terminal',
        timeout=30, what='canonical owner input settled')
    task = h.authority.sessions[h.ref.session_id].task
    if task is not None:
        await asyncio.wait_for(asyncio.shield(task), timeout=30)


@pytest.mark.asyncio
@pytest.mark.parametrize('queued', [False, True], ids=['immediate', 'behind-live-turn'])
async def test_canonical_local_input_releases_through_executor(local_owner, board, queued):
    h = local_owner
    loop_thread = threading.get_ident()
    try:
        if queued:
            await _submit(h, 'hold the first turn', 'first')
            await asyncio.wait_for(h.entered.wait(), timeout=30)
        text = f'release {h.tid}'
        receipt = await _submit(h, text)
        if queued:
            assert get_session_admission(h.db, admission_id=receipt.admission_id)['status'] == 'queued'
            assert h.results == [] and kb.get_task(board, h.tid).status == 'triage'
            h.proceed.set()
        await _settled(h, receipt)
        out, = h.results
        assert out['ok'], out
        assert h.handler_thread != loop_thread
        assert kb.get_task(board, h.tid).status == 'ready'
        assert out['release_receipt']['actor_kind'] == 'agent'
        assert out['release_receipt']['owner_message']['directive'] == text
        # No admission authority leaks back into the caller after the turn.
        from hermes_state_owner_input import current
        assert current(h.agent.session_id) is None
    finally:
        h.proceed.set()
        await h.connection.close()


@pytest.mark.asyncio
@pytest.mark.parametrize('extra,request_id', [
    ({'finite': True}, 'finite'),
    ({'turn_author': {'id': 'bot:peer', 'name': 'peer', 'is_bot': True}}, 'agent'),

])
async def test_noninteractive_canonical_admission_cannot_release(local_owner, board, extra, request_id):
    h = local_owner
    before = release_tests.written(board, h.tid)
    try:
        receipt = await _submit(h, f'release {h.tid}', request_id, **extra)
        await _settled(h, receipt)
        out, = h.results
        assert not out['ok'], out
        assert kb.get_task(board, h.tid).status == 'triage'
        assert release_tests.written(board, h.tid) == before
    finally:
        await h.connection.close()


@pytest.mark.asyncio
async def test_unknown_head_never_runs_a_queued_owner_release(local_owner, board):
    from hermes_state_runtime import (admit_session_input, begin_runtime_epoch,
                                      claim_session_input, recover_session_inputs)
    h = local_owner
    before = release_tests.written(board, h.tid)
    admit_session_input(h.db, epoch=h.authority.epoch, principal_id='human',
        session_id=h.ref.session_id, request_id='lost-turn', payload={'text': 'unfinished work'})
    assert claim_session_input(h.db, epoch=h.authority.epoch, session_id=h.ref.session_id)
    h.authority.epoch = begin_runtime_epoch(h.db, instance_id='restarted-owner')
    recover_session_inputs(h.db, epoch=h.authority.epoch)
    try:
        receipt = await _submit(h, f'release {h.tid}')
        task = h.authority.sessions[h.ref.session_id].task
        if task is not None:
            await asyncio.wait_for(asyncio.shield(task), timeout=30)
        queued = get_session_admission(h.db, admission_id=receipt.admission_id)
        assert queued is not None and queued['status'] == 'queued'
        assert h.results == []
        task_row = kb.get_task(board, h.tid)
        assert task_row is not None and task_row.status == 'triage'
        assert release_tests.written(board, h.tid) == before
    finally:
        await h.connection.close()


@pytest.mark.asyncio
async def test_newer_queued_input_revokes_current_admission_before_tool(local_owner, board):
    h = local_owner
    before = release_tests.written(board, h.tid)

    async def queue_newer(event):
        h.before_tool = None
        await _submit(h, 'actually wait', 'newer-owner-input')

    h.before_tool = queue_newer
    try:
        receipt = await _submit(h, f'release {h.tid}')
        await _settled(h, receipt)
        assert h.results and all(not out['ok'] for out in h.results), h.results
        assert kb.get_task(board, h.tid).status == 'triage'
        assert release_tests.written(board, h.tid) == before
    finally:
        await h.connection.close()
