"""Restart wait behavior contracts."""

import pytest
from tests.gateway.test_wake_during_restart_drain_authority import admissions, authority_route
import asyncio
import time
from types import SimpleNamespace
from unittest.mock import MagicMock
from gateway.config import Platform
from gateway.restart_when_idle import queued_notice_units
from gateway.session import SessionSource
from tests.gateway.restart_test_helpers import make_restart_runner


# A chat message refused by a restart's after-turn wait is answered with the drain notice.
#
# While ``request_restart`` holds the gateway in ``draining`` for an in-flight turn (up to
# ``agent.restart_after_turn_timeout``), the session authority's admission gate refuses every new
# messaging input with ``runtime_draining`` (#152410). That refusal must reach the sender as the same
# "Gateway is restarting" notice the in-process path gives, not escape ``_handle_message`` as an
# exception the adapter turns into the generic "Something went wrong… /retry" turn error. Real
# GatewayRunner, DiscordAdapter and SessionAuthority over SQLite.
@pytest.mark.asyncio
async def test_message_during_restart_wait_gets_the_drain_notice_not_a_turn_error(monkeypatch):
    from agent.i18n import t
    from gateway.platforms.event import MessageEvent

    executed = []
    runner, _adapter, authority, source = await authority_route(monkeypatch, executed)
    runner._restart_requested = True
    runner._draining = True  # request_restart: refusing new turns while the in-flight one finishes

    reply = await runner._handle_message(MessageEvent(text="are you there?", source=source, message_id="B"))

    assert reply == t("gateway.busy.drain_rejected_new_work", action=runner._status_action_gerund())
    assert executed == [] and admissions(runner, authority, source) == []  # nothing half-admitted


# A restart waits for real work only. Two units used to hold it forever:
#
# - a saved async-delegation completion for a platform this gateway has no adapter for: the watcher
#   requeues it every pass (``_completion_delivery_ready`` is False before any delivery attempt is
#   spent), so the queued-notice count never reached zero;
# - a managed worker turn whose tool or model call never returns: the inactivity escape covered
#   in-process chat turns only.
def test_a_completion_with_no_transport_here_does_not_hold_the_restart():
    runner, _adapter = make_restart_runner()  # serves Telegram only
    evt = {"type": "async_delegation", "delegation_id": "d1", "session_key": "agent:main:discord:dm:9"}
    runner._build_process_event_source = lambda _evt: SessionSource(
        platform=Platform.DISCORD, chat_id="9", chat_type="dm", user_id="u1")
    runner._resolve_injection_adapter = lambda _platform, _source: runner.adapters.get(Platform.DISCORD)
    runner._async_notices_in_delivery = [evt]
    assert len(queued_notice_units(runner)) == 1  # not yet tried: a turn may still come of it

    assert asyncio.run(runner._completion_delivery_ready(evt)) is False
    assert queued_notice_units(runner) == []

    # The platform connects: the same notice is deliverable here again, and holds the restart.
    runner.adapters[Platform.DISCORD] = MagicMock(supports_async_delivery=True)
    assert asyncio.run(runner._completion_delivery_ready(evt)) is True
    assert len(queued_notice_units(runner)) == 1


def test_a_managed_turn_silent_past_the_gateway_timeout_does_not_hold_the_restart(monkeypatch):
    from gateway.session_managed_worker import ManagedWorker
    monkeypatch.delenv("HERMES_AGENT_TIMEOUT", raising=False)  # 1800 s
    runner, _adapter = make_restart_runner()
    worker = ManagedWorker(MagicMock(pid=4242))
    worker._arrived = asyncio.Event()
    runner.session_authority = SimpleNamespace(_managed_workers={"s1": worker}, sessions={})
    assert runner._awaitable_work_count() == 1

    worker.last_frame_at = time.monotonic() - 4000  # no frame for longer than agent.gateway_timeout
    assert runner._awaitable_work_count() == 0

    worker._deliver({"type": "delta", "text": "x"})  # a frame arrives: it is live work again
    assert runner._awaitable_work_count() == 1
