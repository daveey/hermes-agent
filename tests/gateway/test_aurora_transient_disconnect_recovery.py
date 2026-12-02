"""Regression tests for Aurora control-plane transient disconnects and pre-coordination local receipts.

Covers the exact failure chain observed during a brief ``hermes-control-plane`` restart:
1. ``_get_with_retry`` retries stale keep-alive ``RemoteProtocolError`` / ``ConnectError`` and
   detaches the stale client without closing it synchronously out from under concurrent threads.
2. ``DurableTurnLease.refresh_tick`` & ``release`` treat transient ``AuroraSessionsError``
   like storage contention (retry instead of hard-interrupting turns or leaking leases), while
   permanent 4xx / pytest-guard ``AuroraSessionsError`` fail fast.
3. ``settle_with_retry``, ``recover_failed_settlement``, and post-recovery lookups retry transient
   ``AuroraSessionsError`` (never spinning on permanent 4xx/guards), and ``_mark_unknown`` updates
   Aurora Postgres via ``patch_admission`` + reconciles steer transfers.
4. ``SessionAuthority._claim_with_retry`` retries transient ``AuroraSessionsError`` instead of
   killing the drain task, and ``_pause`` releases tracked session waiters even when listing fails.
5. ``restore_local_session`` and ``restorable_receipt`` validate ``legacy_session_id`` receipts via
   ``db.get_meta`` under ``HERMES_AURORA_PRIMARY=1`` rather than querying ``_AURORA_NULL_CONN``.
"""
from __future__ import annotations

import asyncio
import json
import time
from dataclasses import asdict
from datetime import UTC, datetime
from types import SimpleNamespace

import httpx
import pytest

from agent.turn_facade_lease import DurableTurnLease, _retry_lease_release
from gateway import session_authority, session_settlement_recovery as recovery
from gateway.config import Platform
from gateway.session import SessionEntry, SessionSource
from gateway.session_authority import SessionAuthority
from gateway.session_contract import SessionActor, SessionRef, Submission
from gateway.session_local_recovery import restorable_receipt, restore_local_session
from gateway.session_policy import build_policy
from hermes_cli import aurora_sessions
from hermes_cli.aurora_sessions import AuroraSessionsError
from hermes_state import SessionDB
from hermes_state_errors import is_transient_aurora_error, is_transient_turn_lease_error
from hermes_state_local import POLICY_PREFIX
from hermes_state_local_migration import LEGACY_PREFIX
from hermes_state_runtime import RuntimeStoreError, begin_runtime_epoch, get_session_admission
from tests.gateway.test_session_local_aurora import _FakeSessionStore
from tests.hermes_cli._fake_aurora_cp import _FakeControlPlane


@pytest.fixture
def aurora_env(monkeypatch):
    cp = _FakeControlPlane()
    client = httpx.Client(base_url="http://127.0.0.1:8780", transport=httpx.MockTransport(cp.handler))
    aurora_sessions.set_http_client_for_tests(client)
    monkeypatch.setenv("HERMES_AURORA_SESSIONS", "1")
    monkeypatch.setenv("HERMES_AURORA_PRIMARY", "1")
    yield cp
    aurora_sessions.set_http_client_for_tests(None)
    client.close()


def _http_status_aurora_error(code: int) -> AuroraSessionsError:
    req = httpx.Request("GET", "http://127.0.0.1:8780/v1/sessions/x")
    resp = httpx.Response(code, request=req)
    cause = httpx.HTTPStatusError(f"HTTP {code}", request=req, response=resp)
    err = AuroraSessionsError(f"GET /v1/sessions/x failed: HTTP {code}")
    err.__cause__ = cause
    return err


def test_transient_aurora_error_classification():
    err = AuroraSessionsError("GET /v1/sessions/x failed: Server disconnected without sending a response.")
    assert is_transient_aurora_error(err) is True
    assert is_transient_turn_lease_error(err) is True
    assert is_transient_aurora_error(_http_status_aurora_error(503)) is True
    assert is_transient_aurora_error(_http_status_aurora_error(429)) is True
    assert is_transient_aurora_error(_http_status_aurora_error(408)) is True
    # Permanent 4xx, decode errors, and pytest live-CP guard are NOT transient.
    assert is_transient_aurora_error(_http_status_aurora_error(401)) is False
    assert is_transient_aurora_error(_http_status_aurora_error(403)) is False
    assert is_transient_aurora_error(_http_status_aurora_error(422)) is False
    decode_err = AuroraSessionsError("bad json")
    decode_err.__cause__ = ValueError("invalid json")
    assert is_transient_aurora_error(decode_err) is False
    guard = AuroraSessionsError("Refusing live Aurora control-plane access in pytest")
    assert is_transient_aurora_error(guard) is False
    assert is_transient_turn_lease_error(guard) is False


def test_get_with_retry_recovers_and_detaches_without_closing_or_aba(monkeypatch):
    calls = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        if calls["n"] == 1:
            raise httpx.RemoteProtocolError("Server disconnected without sending a response.")
        return httpx.Response(200, json={"session": {"id": "s1", "source": "local"}})

    c1 = httpx.Client(base_url="http://127.0.0.1:8780", transport=httpx.MockTransport(handler))
    c2 = httpx.Client(base_url="http://127.0.0.1:8780", transport=httpx.MockTransport(handler))
    monkeypatch.setattr(aurora_sessions, "_TEST_CLIENT_OVERRIDE", None)
    monkeypatch.setattr(aurora_sessions, "_SHARED_CLIENT", c1)
    monkeypatch.setattr(aurora_sessions, "_SHARED_CLIENT_KEY", ("http://127.0.0.1:8780", ""))
    monkeypatch.setattr(aurora_sessions, "_GET_RETRY_DELAYS_S", (0.0, 0.0))

    # Detaching c1 when _SHARED_CLIENT already moved to c2 must be a no-op (ABA-safe).
    monkeypatch.setattr(aurora_sessions, "_SHARED_CLIENT", c2)
    aurora_sessions._detach_stale_client(c1)
    assert aurora_sessions._SHARED_CLIENT is c2
    assert not c1.is_closed and not c2.is_closed

    # Now restore c1 as shared client; RemoteProtocolError detaches c1 without closing it out from under callers.
    monkeypatch.setattr(aurora_sessions, "_SHARED_CLIENT", c1)
    clients = iter([c1, c2])
    monkeypatch.setattr(aurora_sessions, "_get_client", lambda: next(clients))
    try:
        resp = aurora_sessions._get_with_retry("/v1/sessions/s1")
        assert resp.status_code == 200
        assert calls["n"] == 2
        assert aurora_sessions._SHARED_CLIENT is None
        assert not c1.is_closed
    finally:
        c1.close()
        c2.close()


def test_turn_lease_refresh_and_release_retry_on_aurora_disconnect(monkeypatch):
    interrupted = []
    retry_started = []

    class _FakeAgent:
        session_id = "s-aurora"
        _session_turn_lease_refresh_interval = 60.0

        def interrupt(self, msg, **kwargs):
            interrupted.append((msg, kwargs))

    class _FlakyDB:
        db_path = "/tmp/unused.db"
        calls = 0

        def refresh_session_turn_lease(self, sid, holder, **kwargs):
            raise AuroraSessionsError("GET /v1/sessions/s-aurora failed: Server disconnected without sending a response.")

        def release_session_turn_lease(self, sid, holder, **kwargs):
            self.calls += 1
            if self.calls <= 2:
                raise AuroraSessionsError("GET /v1/sessions/s-aurora failed: Server disconnected without sending a response.")

    db = _FlakyDB()
    agent = _FakeAgent()
    lease = DurableTurnLease(agent, db, "s-aurora", "holder-1", expires_at=time.time() + 300.0)
    lease.turn_active = True

    # Transient Aurora disconnect during refresh_tick retries instead of hard-interrupting the turn.
    assert lease.refresh_tick() is None
    assert interrupted == []

    # Release defers to background retry on transient Aurora disconnect instead of giving up.
    monkeypatch.setattr(lease, "_start_release_retry", lambda: retry_started.append(True))
    lease.release()
    assert retry_started == [True]

    # Background release retry loops through transient AuroraSessionsError and succeeds on recovery.
    monkeypatch.setattr("agent.turn_facade_lease._RELEASE_RETRY_FIRST_DELAY_S", 0.001)
    _retry_lease_release(db, "s-aurora", "holder-1", time.time() + 5.0)
    assert db.calls == 3


@pytest.mark.asyncio
async def test_claim_with_retry_and_pause_survive_transient_aurora_disconnect(aurora_env, tmp_path, monkeypatch):
    db = SessionDB(db_path=tmp_path / "unused-state.db")
    epoch = begin_runtime_epoch(db, instance_id="inst-1")
    runner = SimpleNamespace(_draining=False, adapters={}, session_store=_FakeSessionStore())
    authority = SessionAuthority(runner, profile_id=str(tmp_path), instance_id="inst-1", db=db, epoch=epoch)
    db.create_session("s1", source="desktop", model="claude-opus-5-5")
    source = SessionSource(platform=Platform.LOCAL, chat_id="s1", user_id="human", chat_type="dm")
    authority.sessions["s1"] = session_authority.LiveSession(source, "agent:main:local:dm:s1")
    ref = SessionRef(str(tmp_path), "s1")
    actor = SessionActor("human", str(tmp_path), frozenset({"session:submit", "session:read", "session:control"}), "gui")
    monkeypatch.setattr(authority, "authorize", lambda *a, **kw: None)
    monkeypatch.setattr(authority, "_schedule", lambda r: None)
    monkeypatch.setattr(session_authority, "_CLAIM_RETRY_MIN_S", 0.01)
    monkeypatch.setattr(session_authority, "_CLAIM_RETRY_MAX_S", 0.02)

    receipt = await authority.submit(actor, Submission("req-1", ref, {"text": "hello", "finite": True}, "queue"))

    # _pause short-circuits when no waiters exist, and when a waiter exists + listing fails
    # with transient AuroraSessionsError, releases that session's waiter from the in-memory index.
    list_calls = {"n": 0}
    orig_list = session_authority.list_session_admissions

    def failing_list(*a, **kw):
        list_calls["n"] += 1
        raise AuroraSessionsError("CP restarting")

    monkeypatch.setattr(session_authority, "list_session_admissions", failing_list)
    authority._pause(ref, "unknown_execution")
    assert list_calls["n"] == 0  # short-circuited with no waiters

    waiter = asyncio.get_running_loop().create_future()
    authority.waiters[receipt.admission_id] = waiter
    authority._pause(ref, "unknown_execution")
    assert list_calls["n"] == 1
    assert waiter.done()
    with pytest.raises(RuntimeStoreError, match="unknown_execution"):
        waiter.result()
    monkeypatch.setattr(session_authority, "list_session_admissions", orig_list)

    # _claim_with_retry retries transient AuroraSessionsError instead of killing the drain task.
    attempts = {"n": 0}
    orig_claim_next = authority._claim_next

    async def flaky_claim_next(r, live, attempted=None):
        attempts["n"] += 1
        if attempts["n"] <= 2:
            raise AuroraSessionsError("GET /v1/sessions/s1/admissions failed: Server disconnected.")
        return await orig_claim_next(r, live, attempted)

    monkeypatch.setattr(authority, "_claim_next", flaky_claim_next)
    monkeypatch.setattr("gateway.session_local_recovery.restore_local_session", lambda a, sid: ref)
    monkeypatch.setattr("gateway.session_local_recovery.reopen_local_session", lambda a, r: None)
    monkeypatch.setattr("gateway.session_operator.check_local_input", lambda *a, **kw: None)
    monkeypatch.setattr("gateway.session_deferred_pick.apply_deferred_pick", _async_noop)
    monkeypatch.setattr("gateway.session_setting_commands.apply_pending_reasoning", _async_noop)

    claimed = await asyncio.wait_for(authority._claim_with_retry(ref, authority.sessions["s1"]), 5)
    assert claimed is not None
    row, _ = claimed
    assert row["admission_id"] == receipt.admission_id
    assert attempts["n"] == 3

    # Non-transient AuroraSessionsError (401) fails fast in _claim_with_retry (never spins infinitely).
    async def auth_fail_claim_next(r, live, attempted=None):
        raise _http_status_aurora_error(401)

    monkeypatch.setattr(authority, "_claim_next", auth_fail_claim_next)
    with pytest.raises(AuroraSessionsError):
        await asyncio.wait_for(authority._claim_with_retry(ref, authority.sessions["s1"]), 2)


async def _async_noop(*args, **kwargs):
    return None


@pytest.mark.asyncio
async def test_aurora_settlement_retries_marks_unknown_and_reconciles_steers(aurora_env, tmp_path, monkeypatch):
    cp = aurora_env
    db = SessionDB(db_path=tmp_path / "unused-state.db")
    epoch = begin_runtime_epoch(db, instance_id="inst-1")
    runner = SimpleNamespace(_draining=False, adapters={}, session_store=_FakeSessionStore())
    authority = SessionAuthority(runner, profile_id=str(tmp_path), instance_id="inst-1", db=db, epoch=epoch)
    db.create_session("s2", source="desktop", model="claude-opus-5-5")
    source = SessionSource(platform=Platform.LOCAL, chat_id="s2", user_id="human", chat_type="dm")
    authority.sessions["s2"] = session_authority.LiveSession(source, "agent:main:local:dm:s2")
    ref = SessionRef(str(tmp_path), "s2")
    actor = SessionActor("human", str(tmp_path), frozenset({"session:submit", "session:read", "session:control"}), "gui")
    monkeypatch.setattr(authority, "authorize", lambda *a, **kw: None)
    monkeypatch.setattr(authority, "_schedule", lambda r: None)
    monkeypatch.setattr(recovery, "_SETTLE_RETRY_DELAYS_S", (0.01, 0.01))

    # 1. Transient AuroraSessionsError during settlement retries and commits cleanly without falling back to unknown.
    r1 = await authority.submit(actor, Submission("req-ok", ref, {"text": "work", "finite": True}, "queue"))
    claimed1 = aurora_sessions.claim_admission("s2", epoch=epoch, profile_name="default")
    assert claimed1["admission_id"] == r1.admission_id
    authority.pending_results[r1.admission_id] = {"result": {"final_response": "ok", "completed": True}, "usage": {}}

    from gateway import session_results
    orig_finish = session_results.finish_result
    settle_attempts = {"n": 0}

    def flaky_finish(*args, **kwargs):
        settle_attempts["n"] += 1
        if settle_attempts["n"] == 1:
            raise AuroraSessionsError("PATCH /v1/admissions failed: Server disconnected.")
        return orig_finish(*args, **kwargs)

    monkeypatch.setattr(session_results, "finish_result", flaky_finish)
    advance = await recovery.settle_and_deliver(authority, authority.sessions["s2"], ref, claimed1, "ok", "completed")
    assert advance is True
    assert settle_attempts["n"] == 2
    assert cp.admissions[r1.admission_id]["status"] == "terminal"

    # 2. Persistent settlement error -> recover_failed_settlement retries transient _mark_unknown errors,
    # transitions Postgres admission to 'unknown', reconciles delivered + undelivered steers, and retries
    # transient errors on post-recovery get_session_admission lookup.
    r2 = await authority.submit(actor, Submission("req-unk", ref, {"text": "work2", "finite": True}, "queue"))
    claimed2 = aurora_sessions.claim_admission("s2", epoch=epoch, profile_name="default")
    assert claimed2["admission_id"] == r2.admission_id
    authority.pending_results[r2.admission_id] = {"result": {"final_response": "saved", "completed": True}, "usage": {}}

    # Stage one undelivered steer and one delivered steer attached to claimed2's generation.
    s_undeliv = await authority.submit(actor, Submission("steer-u", ref, {"text": "steer u"}, "queue"))
    s_deliv = await authority.submit(actor, Submission("steer-d", ref, {"text": "steer d"}, "queue"))
    for sid_s in (s_undeliv.admission_id, s_deliv.admission_id):
        cp.admissions[sid_s]["status"] = "terminal"
        cp.admissions[sid_s]["outcome"] = "steering"
        cp.admissions[sid_s]["generation"] = claimed2["generation"]
        cp.admissions[sid_s]["owner_epoch"] = epoch
    monkeypatch.setattr(recovery, "_transfers", lambda *a: {s_undeliv.admission_id: False, s_deliv.admission_id: True})

    orig_mark = recovery._mark_unknown
    mark_attempts = {"n": 0}

    def flaky_mark(*a, **kw):
        mark_attempts["n"] += 1
        if mark_attempts["n"] == 1:
            raise AuroraSessionsError("CP still restarting during _mark_unknown")
        return orig_mark(*a, **kw)

    monkeypatch.setattr(recovery, "_mark_unknown", flaky_mark)
    orig_get_adm = recovery.get_session_admission
    lookup_attempts = {"n": 0}

    def flaky_lookup(*a, **kw):
        lookup_attempts["n"] += 1
        if lookup_attempts["n"] == 1:
            raise AuroraSessionsError("CP blip on post-recovery lookup")
        return orig_get_adm(*a, **kw)

    monkeypatch.setattr(recovery, "get_session_admission", flaky_lookup)
    orig_sleep = asyncio.sleep
    monkeypatch.setattr(recovery.asyncio, "sleep", lambda _s: orig_sleep(0.01))
    monkeypatch.setattr(
        session_results,
        "finish_result",
        lambda *a, **kw: (_ for _ in ()).throw(AuroraSessionsError("CP down during settle")),
    )

    advance2 = await recovery.settle_and_deliver(authority, authority.sessions["s2"], ref, claimed2, "saved", "completed")
    assert advance2 is False
    assert mark_attempts["n"] == 2
    assert lookup_attempts["n"] == 2
    assert cp.admissions[r2.admission_id]["status"] == "unknown"
    assert cp.admissions[s_undeliv.admission_id]["status"] == "queued"
    assert cp.admissions[s_deliv.admission_id]["status"] == "terminal"
    assert cp.admissions[s_deliv.admission_id]["outcome"] == "interrupted"
    assert get_session_admission(db, admission_id=r2.admission_id)["status"] == "unknown"
    assert r2.admission_id in authority.pending_results

    # 3. _mark_unknown stale_generation fallback returns 'unknown' or 'terminal' idempotently when already transitioned.
    monkeypatch.setattr(recovery, "_mark_unknown", orig_mark)
    monkeypatch.setattr(recovery, "_transfers", lambda *a: None)
    assert recovery._mark_unknown(authority, claimed2) == "unknown"
    cp.admissions[r2.admission_id]["status"] = "terminal"
    assert recovery._mark_unknown(authority, claimed2) == "terminal"

    # 4. Permanent 403 AuroraSessionsError fails fast in recover_failed_settlement (never spins forever).
    monkeypatch.setattr(recovery, "_mark_unknown", lambda *a, **kw: (_ for _ in ()).throw(_http_status_aurora_error(403)))
    with pytest.raises(AuroraSessionsError):
        await asyncio.wait_for(recovery.recover_failed_settlement(authority, claimed2), 2)


def test_restore_and_restorable_receipt_validate_legacy_via_aurora_meta(aurora_env, tmp_path):
    db = SessionDB(db_path=tmp_path / "unused-state.db")
    epoch = begin_runtime_epoch(db, instance_id="inst-1")
    runner = SimpleNamespace(_draining=False, adapters={}, session_store=_FakeSessionStore())
    authority = SessionAuthority(runner, profile_id=str(tmp_path), instance_id="inst-1", db=db, epoch=epoch)

    sid = "local-legacy1234"
    source = SessionSource(platform=Platform.LOCAL, chat_id=sid, user_id="uid:1000", chat_type="dm")
    route = _FakeSessionStore._generate_session_key(source)
    entry = SessionEntry(
        session_key=route,
        session_id=sid,
        created_at=datetime(2026, 12, 1, tzinfo=UTC),
        updated_at=datetime(2026, 12, 1, tzinfo=UTC),
        origin=source,
    )
    policy = build_policy(
        {"source": "gui", "cwd": str(tmp_path), "model": "claude-opus-5-5"},
        {},
        client_local=True,
    )
    aurora_sessions.primary_upsert_session(
        sid,
        source="desktop",
        profile_name="default",
        model="claude-opus-5-5",
        cwd=str(tmp_path),
        metadata={
            "user_id": "uid:1000",
            "session_key": route,
            "chat_id": sid,
            "chat_type": "dm",
            "origin_json": json.dumps(source.to_dict()),
        },
    )
    db.save_gateway_routing_entry(route, json.dumps(entry.to_dict()), scope="")
    receipt = {
        "profile_id": str(tmp_path),
        "principal_id": "uid:1000",
        "request_id": "adopted-legacy",
        "session_id": sid,
        "legacy_session_id": sid,
        "route": route,
        "entry": entry.to_dict(),
        "policy": asdict(policy),
        "lineage": [sid],
    }
    db.set_meta(POLICY_PREFIX + sid, json.dumps(receipt))

    # Fails closed without matching LEGACY_PREFIX marker in Aurora meta.
    with pytest.raises(RuntimeStoreError, match="storage_unavailable"):
        restore_local_session(authority, sid)
    with pytest.raises(RuntimeStoreError, match="storage_unavailable"):
        restorable_receipt(authority, sid)

    # Fails closed on mismatched LEGACY_PREFIX principal_id.
    db.set_meta(
        LEGACY_PREFIX + sid,
        json.dumps({"session_id": sid, "profile_id": str(tmp_path), "principal_id": "uid:9999", "legacy_session_id": sid}),
    )
    with pytest.raises(RuntimeStoreError, match="storage_unavailable"):
        restore_local_session(authority, sid)

    # Restores cleanly via both restorable_receipt and restore_local_session once matching marker is stored.
    db.set_meta(
        LEGACY_PREFIX + sid,
        json.dumps({"session_id": sid, "profile_id": str(tmp_path), "principal_id": "uid:1000", "legacy_session_id": sid}),
    )
    got_receipt, got_entry = restorable_receipt(authority, sid)
    assert got_receipt["session_id"] == sid and got_entry.session_id == sid
    ref = restore_local_session(authority, sid)
    assert ref.session_id == sid
    assert sid in authority.sessions
