"""Regression tests for surviving transient Aurora control-plane disconnects on realign/upstream-v2."""

from __future__ import annotations

import asyncio
from contextvars import ContextVar
import threading
import time
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from agent.turn_facade_lease import DurableTurnLease
from gateway import session_settlement_recovery as recovery
from gateway.session_authority import SessionAuthority
from gateway.session_contract import SessionRef
from hermes_cli.control_plane import ControlPlaneError
from persistence.aurora import _transport as aurora_transport
from persistence.aurora._admissions import AuroraAdmissions
from persistence.aurora._base import Context
from persistence.aurora._transport import AuroraTransport
from persistence.core.context import ProfileScope
from persistence.core.errors import (
    AuthorityRefusal,
    PermanentStoreError,
    StoreContention,
    StoreUnavailable,
    TransientStoreError,
)


class _StubCPClient:
    def __init__(self, responses):
        self._responses = list(responses)
        self.calls: list[tuple[str, str, dict | None, object]] = []

    def request(self, method: str, path: str, *, query=None, body=None):
        self.calls.append((method, path, query, body))
        item = self._responses.pop(0)
        if isinstance(item, Exception):
            raise item
        return item


def _admission_payload(
    admission_id: str,
    *,
    status: str = "started",
    outcome: str | None = None,
    epoch: int = 7,
    generation: int = 2,
    session_id: str = "local-sess-1",
) -> dict:
    return {
        "admission_id": admission_id,
        "profile_name": "default",
        "session_id": session_id,
        "target_session_id": session_id,
        "request_id": f"req-{admission_id}",
        "principal_id": "uid:1000",
        "intent": "queue",
        "payload": {"text": "hi"},
        "status": status,
        "outcome": outcome,
        "owner_epoch": epoch,
        "generation": generation,
        "seq": 1,
        "created_at": 1700000000.0,
        "updated_at": 1700000000.0,
    }


def test_aurora_transport_retries_idempotent_get_on_transient_errors(monkeypatch):
    monkeypatch.setattr(aurora_transport, "_GET_RETRY_DELAYS_S", (0.0, 0.0, 0.0))
    client = _StubCPClient([
        ControlPlaneError("GET /v1/sessions/s1 failed: connection reset", status=None),
        ControlPlaneError("HTTP 503 GET /v1/sessions/s1: unavailable", status=503, detail={"detail": "unavailable"}),
        {"session": {"id": "s1"}},
    ])
    transport = AuroraTransport(client=client)
    out = transport.request("GET", "/v1/sessions/s1")
    assert out == {"session": {"id": "s1"}}
    assert len(client.calls) == 3


@pytest.mark.parametrize(
    "method,err,expected",
    [
        ("POST", ControlPlaneError("POST failed: reset", status=None), StoreUnavailable),
        ("PATCH", ControlPlaneError("HTTP 503", status=503), TransientStoreError),
        ("GET", ControlPlaneError("GET /x: non-JSON response", status=None), StoreUnavailable),
        ("GET", ControlPlaneError("HTTP 500", status=500), PermanentStoreError),
        ("GET", ControlPlaneError("HTTP 400", status=400, detail={"detail": "invalid_params"}), AuthorityRefusal),
    ],
)
def test_aurora_transport_does_not_retry_writes_or_permanent_errors(monkeypatch, method, err, expected):
    monkeypatch.setattr(aurora_transport, "_GET_RETRY_DELAYS_S", (0.0, 0.0))
    client = _StubCPClient([err, {"ok": True}])
    transport = AuroraTransport(client=client)
    with pytest.raises(expected):
        transport.request(method, "/x")
    assert len(client.calls) == 1


@pytest.mark.parametrize("status", [None, 408, 429, 502, 503, 504])
def test_control_plane_availability_failure_is_not_disk_full_or_replayable(status):
    from storage_errors import classify_persistence_error, is_backend_unreachable

    error = ControlPlaneError("POST /v1/sessions/s1/messages failed: timed out", status=status)
    client = _StubCPClient([error, {"ok": True}])
    expected = StoreUnavailable if status is None else TransientStoreError
    with pytest.raises(expected) as caught:
        AuroraTransport(client=client).request("POST", "/v1/sessions/s1/messages")
    assert len(client.calls) == 1
    assert caught.value.__cause__ is error
    assert classify_persistence_error(caught.value) == "store_unavailable"
    assert not is_backend_unreachable(caught.value)
    if status is not None:
        assert caught.value.reason == ("busy" if status in (429, 503) else None)


def _fake_lease(refresh_side_effect=None, release_side_effect=None) -> tuple[DurableTurnLease, MagicMock, MagicMock]:
    agent = MagicMock()
    agent.session_id = "local-sess-1"
    agent._session_turn_lease_refresh_interval = 15.0
    agent._active_session_turn_lease_holder = "holder-1"
    agent._active_session_turn_lease_ttl_seconds = 300.0
    coord = MagicMock()
    if refresh_side_effect is not None:
        coord.refresh_turn_lease.side_effect = refresh_side_effect
    if release_side_effect is not None:
        coord.release_turn_lease.side_effect = release_side_effect
    persistence = SimpleNamespace(coordination=coord)
    lease = DurableTurnLease(
        agent=agent,
        db=None,
        session_id="local-sess-1",
        holder="holder-1",
        expires_at=time.time() + 300.0,
        persistence=persistence,
    )
    lease.turn_active = True
    return lease, agent, coord


@pytest.mark.parametrize(
    "exc",
    [StoreUnavailable("connection refused"), TransientStoreError("503", reason="busy")],
)
def test_turn_lease_refresh_survives_transient_aurora_disconnect(exc):
    lease, agent, coord = _fake_lease(refresh_side_effect=[exc, True])
    assert lease.refresh_tick() is None
    agent.interrupt.assert_not_called()
    assert lease.refresh_tick() is None
    agent.interrupt.assert_not_called()
    assert coord.refresh_turn_lease.call_count == 2


def test_turn_lease_refresh_interrupts_on_permanent_error_or_exhausted_deadline():
    lease, agent, _ = _fake_lease(refresh_side_effect=PermanentStoreError("boom"))
    assert lease.refresh_tick() is False
    agent.interrupt.assert_called_once()

    lease2, agent2, _ = _fake_lease(refresh_side_effect=StoreUnavailable("down"))
    lease2._authority_deadline = time.time() + 10.0  # less than refresh_interval + margin
    assert lease2.refresh_tick() is False
    agent2.interrupt.assert_called_once()


def test_turn_lease_release_starts_background_retry_thread_with_context(monkeypatch):
    monkeypatch.setattr("agent.turn_facade_lease._RELEASE_RETRY_DELAYS_S", (0.0, 0.0))
    marker: ContextVar[str] = ContextVar("turn_lease_release_test_marker", default="unset")
    done = threading.Event()
    observed_ctx: list[str] = []
    attempts = 0

    def _release(*, session_id: str, holder: str) -> None:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise StoreUnavailable("down")
        observed_ctx.append(marker.get())
        done.set()

    lease, agent, _ = _fake_lease(release_side_effect=_release)
    tok = marker.set("profile-ctx-ok")
    try:
        lease.release()
    finally:
        marker.reset(tok)

    assert agent._active_session_turn_lease_holder is None
    assert done.wait(timeout=5.0), "background lease-release retry thread did not run"
    assert attempts == 2
    assert observed_ctx == ["profile-ctx-ok"]


def test_aurora_mark_unknown_reconciles_steers_and_handles_stale_generation_race(tmp_path):
    adm_id = "adm-main"
    steer_undelivered = "adm-steer-q"
    steer_delivered = "adm-steer-d"
    client = _StubCPClient([
        {"admission": _admission_payload(adm_id, status="started")},
        ControlPlaneError("HTTP 409", status=409, detail={"detail": {"reason": "stale_generation"}}),
        {"admission": _admission_payload(adm_id, status="unknown")},
        {"reverted": True},
        {"admission": _admission_payload(steer_delivered, status="terminal", outcome="interrupted")},
    ])
    ctx = Context(transport=AuroraTransport(client=client), scope=ProfileScope(profile_dir=tmp_path, name="default"), read_only=False)
    repo = AuroraAdmissions(ctx)

    status = repo.mark_unknown(
        epoch=7,
        admission_id=adm_id,
        generation=2,
        transfers={steer_undelivered: False, steer_delivered: True},
    )
    assert status == "unknown"
    methods_paths = [(m, p, b) for m, p, _, b in client.calls]
    assert methods_paths[3] == (
        "PATCH",
        f"/v1/admissions/{steer_undelivered}",
        {"epoch": 7, "profile_name": "default", "revert_steer": True, "expected_generation": 2},
    )
    assert methods_paths[4] == (
        "PATCH",
        f"/v1/admissions/{steer_delivered}",
        {
            "epoch": 7,
            "expected_owner_epoch": 7,
            "profile_name": "default",
            "status": "terminal",
            "outcome": "interrupted",
            "expected_status": "terminal",
            "expected_generation": 2,
        },
    )


@pytest.mark.asyncio
async def test_retry_storage_read_retries_remote_outages_but_not_sqlite_contention(monkeypatch):
    monkeypatch.setattr(recovery, "_SETTLE_RETRY_DELAYS_S", (0.0, 0.0))
    calls = []

    def flaky_remote():
        calls.append(1)
        if len(calls) < 3:
            raise StoreUnavailable("cp restarting")
        return {"ok": True}

    assert await recovery._retry_storage_read(flaky_remote, label="test") == {"ok": True}
    assert len(calls) == 3

    sqlite_calls = []

    def locked():
        sqlite_calls.append(1)
        raise StoreContention("database is locked")

    with pytest.raises(StoreContention):
        await recovery._retry_storage_read(locked, label="test")
    assert len(sqlite_calls) == 1


@pytest.mark.asyncio
async def test_session_authority_pause_short_circuits_and_falls_back_on_store_unavailable():
    admissions = MagicMock()
    admissions.list.side_effect = StoreUnavailable("cp down")
    persistence = SimpleNamespace(admissions=admissions)
    auth = SessionAuthority(runner=MagicMock(), profile_id="p", instance_id="i", epoch=1, persistence=persistence)
    ref = SessionRef("p", "local-sess-1")

    # No waiters -> short-circuit without hitting storage.
    auth._pause(ref, "session_busy")
    admissions.list.assert_not_called()

    # With indexed waiters + storage outage -> releases matching waiters without raising.
    loop = asyncio.get_running_loop()
    w1, w2 = loop.create_future(), loop.create_future()
    auth.waiters["adm-1"] = w1
    auth.waiters["adm-2"] = w2
    auth._admission_sessions["adm-1"] = "local-sess-1"
    auth._admission_sessions["adm-2"] = "local-other"

    auth._pause(ref, "unknown_execution")
    admissions.list.assert_called_once_with(session_id="local-sess-1")
    assert w1.done() and isinstance(w1.exception(), AuthorityRefusal)
    assert not w2.done()
    assert "adm-1" not in auth._admission_sessions
    assert auth._admission_sessions["adm-2"] == "local-other"

    # Replaying an already-terminal admission must not leak into _admission_sessions.
    auth._publish_pending = MagicMock()
    auth._receipt = MagicMock(return_value="rcpt")
    auth._admitted(ref, None, {"admission_id": "adm-term", "status": "terminal"})
    assert "adm-term" not in auth._admission_sessions
    auth._admitted(ref, None, {"admission_id": "adm-queued", "status": "queued"})
    assert auth._admission_sessions["adm-queued"] == "local-sess-1"
