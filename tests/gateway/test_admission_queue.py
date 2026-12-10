"""Admission queue behavior contracts."""

import pytest
from persistence.authority.vocabulary import ADMISSION_QUEUE_MAX
from persistence.core.errors import AuthorityRefusal
from tests.fixtures.storage_holder import raw_holder
from tests.gateway.test_session_authority_cancel_settlement import _authority, _submit
from gateway.platforms.event import MessageEvent
from gateway.session_contract import Submission
from gateway.session_ingress import admit_message
from tests.gateway.test_session_authority_cancel_settlement import ACTOR, REF


# A session's durable FIFO holds at most main's busy-queue cap of queued inputs (N62), paused or not (B2-07).
@pytest.mark.asyncio
async def test_queued_inputs_past_the_cap_are_refused_queue_full_and_retries_replay(tmp_path, monkeypatch):
    db, authority = _authority(tmp_path, monkeypatch)
    store = authority.persistence
    monkeypatch.setattr(authority, '_schedule', lambda ref: None)  # one turn runs forever: nothing drains
    with db:
        for n in range(ADMISSION_QUEUE_MAX):
            await _submit(authority, f'r{n}')
        with pytest.raises(AuthorityRefusal) as refused:
            await _submit(authority, 'overflow')
        assert refused.value.reason == 'queue_full'
        assert len(store.admissions.list(session_id='s')) == ADMISSION_QUEUE_MAX
        # An exact retry of accepted input is a replay, never a refusal.
        assert (await _submit(authority, 'r0')).status == 'queued'

        # Paused behind an unknown turn (B2-07): main's cap still holds, so the backlog that runs after
        # Discard stays bounded. The paused head is the in-flight turn (main never counted it either).
        raw_holder(store)._execute_write(lambda conn: conn.execute(
            "UPDATE session_admissions SET status='unknown' WHERE request_id='r0'"))
        assert (await _submit(authority, 'refill')).status == 'queued'
        for request_id in ('paused-overflow', 'paused-overflow-2'):
            with pytest.raises(AuthorityRefusal) as paused:
                await _submit(authority, request_id)
            assert paused.value.reason == 'queue_full'
        assert len(store.admissions.list(session_id='s')) == ADMISSION_QUEUE_MAX + 1


# A messaging follow-up past the FIFO cap gets a plain queue_full notice, not a turn error (N62).
@pytest.mark.asyncio
async def test_messaging_overflow_is_answered_with_a_queue_full_notice(tmp_path, monkeypatch):
    db, authority = _authority(tmp_path, monkeypatch)
    monkeypatch.setattr(authority, '_schedule', lambda ref: None)  # the running turn never drains

    async def admit_native(event):
        return await authority.submit(ACTOR, Submission(event.text, REF, {'text': event.text}, 'queue'))
    monkeypatch.setattr(authority, 'admit_native', admit_native)
    with db:
        for n in range(ADMISSION_QUEUE_MAX):
            await _submit(authority, f'r{n}')
        reply = await admit_message(authority, MessageEvent(text='overflow', source=authority.sessions['s'].source))
        assert reply is not None and 'Too many messages' in reply, reply
        assert len(authority.persistence.admissions.list(session_id='s')) == ADMISSION_QUEUE_MAX
