"""Session authority behavior contracts."""

import asyncio
import threading
import types
from gateway.session_authority import SessionAuthority
from types import SimpleNamespace
import pytest
from tests.gateway.test_session_authority_cancel_settlement import ACTOR, REF, _authority, _submit


# Regression (NousResearch/hermes-agent#145022 field data): SessionAuthority.receipt must
# not run the admission read on the gateway event loop.
#
# Kanban workers poll this route while a card runs; on a multiplex host (21 profiles, one
# gateway in the field report) the synchronous store read held the shared owner loop long
# enough to miss the liveness probe and trigger exit-75 self-kills. The sibling claim/cancel
# paths already read through asyncio.to_thread; a regression that pulls receipt back on-loop
# must fail here.
def test_receipt_reads_the_admission_off_the_event_loop(monkeypatch):
    seen = {}

    class _Admissions:
        def get(self, *, admission_id):
            seen['thread'] = threading.get_ident()
            seen['admission_id'] = admission_id
            return {'target_session_id': 's1', 'principal_id': 'p1', 'status': 'terminal'}

    authority = types.SimpleNamespace(
        authorize=lambda *args: None,
        persistence=types.SimpleNamespace(admissions=_Admissions()),
        sessions={'s1': types.SimpleNamespace(settling={}, relational_receipt=None,
                                              event_stream=types.SimpleNamespace(lock=threading.Lock()))},
        _receipt=lambda row, ref: row)
    # Patch the bindings the method body reads, keeping the test about thread affinity.
    monkeypatch.setattr('gateway.session_authority.admission_row', lambda record: record)
    actor = types.SimpleNamespace(subject='p1', capabilities={'session:submit', 'session:control'})
    ref = types.SimpleNamespace(session_id='s1')

    receipt = asyncio.run(SessionAuthority.receipt(authority, actor, ref, 'adm-1'))

    assert receipt['status'] == 'terminal'
    assert seen['admission_id'] == 'adm-1'
    # asyncio.run drives the coroutine on THIS thread, so a to_thread read lands on a
    # different ident; a synchronous read (the stall) would record this thread's ident.
    assert seen['thread'] != threading.get_ident()


# A Stop for a turn whose execution already returned never reaches the next turn's agent (#143290).
@pytest.mark.asyncio
async def test_stop_while_the_finished_turn_settles_spares_the_next_turns_agent(tmp_path, monkeypatch):
    from gateway import session_finite, session_settlement_recovery

    db, authority = _authority(tmp_path, monkeypatch)
    stops = []
    next_agent = SimpleNamespace(interrupt=lambda *a, **k: stops.append('next'))
    # Own-agent runs (/v1/runs) install the next turn's agent on the route before it is claimed.
    authority.runner._running_agents = {'route': next_agent}
    authority.runner._resident_agent_for = lambda route: next_agent
    returned, settle = asyncio.Event(), asyncio.Event()
    settle_with_retry = session_settlement_recovery.settle_with_retry

    async def lagging_settlement(*args):
        returned.set()
        await asyncio.wait_for(settle.wait(), 5)
        return await settle_with_retry(*args)
    monkeypatch.setattr(session_settlement_recovery, 'settle_with_retry', lagging_settlement)
    monkeypatch.setattr(session_finite, 'execute_finite_admission',
                        lambda authority, ref, row: asyncio.sleep(0, result='done'))

    with db:
        await _submit(authority, 'finished')
        await asyncio.wait_for(returned.wait(), 5)
        handle = authority._handle(REF)
        assert handle.execution_state == 'running'  # the lagging settlement still reads as its claim
        await authority.interrupt(ACTOR, REF, handle.execution_generation)
        settle.set()
        await asyncio.wait_for(authority.sessions['s'].task, 5)
    assert stops == [], 'the Stop for the returned turn must not cancel the next one'
