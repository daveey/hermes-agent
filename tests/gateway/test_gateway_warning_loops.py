"""Regression tests for recurring gateway warning loops:

1. Permanently-invalid local receipts (``stored identity mismatch``) quarantined on refusal
   instead of re-scanning and warning on every recovery pass.
2. Watch/completion notifications refused with ``stale_epoch`` retired immediately instead
   of retrying in a backoff loop.
"""
from __future__ import annotations

import asyncio
import json
import logging
import queue
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from gateway.config import Platform
from gateway.session import SessionSource
from gateway.wake import PERMANENT_REFUSAL_REASONS, WakeNotAccepted
from persistence.core.errors import AuthorityRefusal
from persistence.core.identity import SessionId


def test_stale_epoch_is_a_permanent_refusal_reason():
    assert "stale_epoch" in PERMANENT_REFUSAL_REASONS


@pytest.mark.asyncio
async def test_drain_watch_notifications_retires_stale_epoch_without_requeue(caplog):
    from gateway.run_notifications import GatewayNotificationsMixin

    class _StubRunner(GatewayNotificationsMixin):
        def __init__(self):
            self.adapters = {Platform.LOCAL: MagicMock(supports_async_delivery=True)}
            self.config = SimpleNamespace(multiplex_profiles=False)
            self.session_authority = SimpleNamespace(profile_id="/tmp/test", epoch=1)
            self.session_store = MagicMock()

        def _load_background_notifications_mode(self):
            return "concise"

        def _build_process_event_source(self, evt):
            return SessionSource(platform=Platform.LOCAL, chat_id=evt["chat_id"], user_id="uid:1000", chat_type="dm")

        def _resolve_injection_adapter(self, platform_name, source=None):
            return self.adapters[Platform.LOCAL]

        async def _watch_pin_gone(self, evt, refusal, *, log=True):
            return False

    runner = _StubRunner()
    q: queue.Queue = queue.Queue()
    evt = {
        "type": "watch_match",
        "session_id": "proc_stale1",
        "event_id": "evt_1",
        "platform": "local",
        "chat_id": "local-stale-test",
        "session_key": "agent:main:local:dm:local-stale-test",
        "pattern": "READY",
        "match_line": "READY",
    }
    q.put(evt)

    with (
        pytest.MonkeyPatch.context() as mp,
        caplog.at_level(logging.WARNING, logger="gateway.run"),
    ):
        import contextlib
        mp.setattr(
            "gateway.run_notifications.completion_event_scope_or_refuse",
            AsyncMock(return_value=contextlib.nullcontext()),
        )
        mp.setattr("gateway.session_local_recovery.restore_completion_route", lambda *a, **k: None)
        mp.setattr("gateway.session_detached.follow_detached_pin", AsyncMock(side_effect=lambda _r, e: e))
        mp.setattr("gateway.session_authorities.active_authority", lambda _r: runner.session_authority)
        mp.setattr(
            "gateway.session_automation.admit_process_notice",
            AsyncMock(side_effect=AuthorityRefusal("stale_epoch")),
        )
        await runner._drain_watch_notifications(q)

    assert q.empty(), "stale_epoch watch notification must be retired, not requeued"
    warnings = [r.message for r in caplog.records if "stale_epoch" in r.message]
    assert len(warnings) == 1
    assert "Retiring watch_match notification" in warnings[0]


@pytest.mark.asyncio
async def test_deliver_completion_notification_retires_stale_epoch_and_defers_durable_claim():
    from gateway.run_notifications import GatewayNotificationsMixin

    settled: list[tuple[str, str, str]] = []

    class _StubRunner(GatewayNotificationsMixin):
        def __init__(self):
            self._completion_delivery_lock = __import__("threading").Lock()
            self._completion_deliveries_inflight = set()
            self._completion_deliveries_delivered = {}
            self._completion_delivery_retention = 16
            self.session_authority = None

        async def _prepare_durable_completion_claim(self, evt):
            if evt.get("delegation_id"):
                return SimpleNamespace(
                    skip=False, retry=False, claim_id="claim-1",
                    delegation_id=evt["delegation_id"], owner_session_id="",
                    proven_session_id="", defer=False,
                )
            return SimpleNamespace(
                skip=False, retry=False, claim_id=None, delegation_id="",
                owner_session_id="", proven_session_id="", defer=False,
            )

        def _settle_durable_claim(self, operation, delegation_id, claim_id):
            settled.append((operation, delegation_id, claim_id))

        async def _completion_delivery_ready(self, evt):
            return True

        async def _inject_watch_notification(self, synth_text, evt, *, raise_not_accepted=False):
            exc = WakeNotAccepted("stale_epoch", reason="stale_epoch")
            exc.permanent = True
            raise exc

    runner = _StubRunner()

    # 1. Process completion (no durable claim): returns None so _watch_process stops immediately.
    proc_evt = {"type": "completion", "session_id": "proc_1", "started_at": 12345.0}
    result = await runner._deliver_completion_notification("done", proc_evt)
    assert result is None
    assert settled == []

    # 2. Durable async-delegation completion: defers the claim for the new epoch owner and returns None.
    deleg_evt = {"type": "async_delegation", "delegation_id": "del_1"}
    result2 = await runner._deliver_completion_notification("done", deleg_evt)
    assert result2 is None
    assert len(settled) == 1 and settled[0][:2] == ("defer", "del_1")


def test_aurora_bindings_quarantine_receipt(tmp_path):
    from persistence.aurora._bindings import AuroraBindings, ensure_binding_tables
    from persistence.aurora._local import LocalCoordination
    from persistence.sqlite.authority._local import QUARANTINED_POLICY_PREFIX
    from persistence.sqlite.conversation._store.local import POLICY_PREFIX
    from persistence.sqlite.conversation._store.local_migration import LEGACY_PREFIX
    from persistence.sqlite.conversation._store.retirement import VIEWER_CLOSE_PREFIX

    local_db = LocalCoordination(tmp_path / "aurora-coordination.db", read_only=False)
    epoch = 2
    local_db.write(lambda conn: local_db.check_epoch(conn, epoch, write=True))
    bindings = AuroraBindings(local_db)
    sid = SessionId("local-orphan-aurora-1")
    raw_receipt = json.dumps({"session_id": sid, "entry": {"session_id": sid}})

    def _seed(conn):
        conn.execute(
            "INSERT INTO state_meta(key, value) VALUES (?, ?)",
            (POLICY_PREFIX + sid, raw_receipt),
        )
        conn.execute(
            "INSERT INTO state_meta(key, value) VALUES (?, ?)",
            (LEGACY_PREFIX + sid, sid),
        )
        conn.execute(
            "INSERT INTO state_meta(key, value) VALUES (?, ?)",
            (VIEWER_CLOSE_PREFIX + sid, "{}"),
        )

    local_db.write(_seed, setup=ensure_binding_tables)
    assert sid in bindings.boot_session_ids()

    # Stale epoch refuses without touching state_meta.
    with pytest.raises(AuthorityRefusal, match="stale_epoch"):
        bindings.quarantine_receipt(epoch=epoch - 1, session_id=sid, reason="stored identity mismatch")
    assert sid in bindings.boot_session_ids()

    # Valid epoch quarantines and removes live markers.
    assert bindings.quarantine_receipt(epoch=epoch, session_id=sid, reason="stored identity mismatch") is True
    assert sid not in bindings.boot_session_ids()
    # Second call is a clean no-op.
    assert bindings.quarantine_receipt(epoch=epoch, session_id=sid, reason="stored identity mismatch") is False

    def _check(conn):
        q = conn.execute("SELECT value FROM state_meta WHERE key = ?", (QUARANTINED_POLICY_PREFIX + sid,)).fetchone()
        legacy = conn.execute("SELECT value FROM state_meta WHERE key = ?", (LEGACY_PREFIX + sid,)).fetchone()
        vc = conn.execute("SELECT value FROM state_meta WHERE key = ?", (VIEWER_CLOSE_PREFIX + sid,)).fetchone()
        return q, legacy, vc

    q_row, legacy_row, vc_row = local_db.read(_check, default=(None, None, None))
    assert q_row is not None
    payload = json.loads(q_row["value"])
    assert payload["reason"] == "stored identity mismatch"
    assert payload["receipt"] == raw_receipt
    assert legacy_row is None
    assert vc_row is None


@pytest.mark.asyncio
async def test_recover_local_sessions_quarantines_orphaned_receipt_once(tmp_path, monkeypatch, caplog):
    from gateway.session_local import create_local_session
    from gateway.session_local_recovery import local_receipt_ids, recover_local_sessions
    from tests.gateway.test_local_receipt_untracked_compression import _owner
    from tests.fixtures.storage_holder import raw_holder

    authority, connection = await _owner(tmp_path, monkeypatch, "first")
    try:
        ref = create_local_session(
            authority,
            connection.actor,
            {"request_id": "r-orphan", "source": "tui", "cwd": str(tmp_path), "model": "m", "toolsets": []},
        )
        sid = ref.session_id
        # Remove the backing session row while leaving the local creation receipt behind.
        raw_holder(authority.persistence)._execute_write(
            lambda conn: conn.execute("DELETE FROM sessions WHERE id = ?", (sid,))
        )
        authority.sessions.pop(sid, None)
        assert sid in local_receipt_ids(authority)

        # Run recovery off-loop (matching startup worker behavior): first pass warns + quarantines.
        with caplog.at_level(logging.WARNING, logger="gateway.session_local_recovery"):
            await asyncio.to_thread(recover_local_sessions, authority)
        first_pass_warnings = [r.message for r in caplog.records if sid in r.message]
        assert len(first_pass_warnings) == 1
        assert "quarantined permanently invalid receipt" in first_pass_warnings[0]
        assert sid not in local_receipt_ids(authority)

        # Second pass emits 0 warnings.
        caplog.clear()
        with caplog.at_level(logging.WARNING, logger="gateway.session_local_recovery"):
            await asyncio.to_thread(recover_local_sessions, authority)
        assert not [r.message for r in caplog.records if sid in r.message]
    finally:
        await connection.close()
        from persistence_assembly import close_stores_under
        close_stores_under(authority.persistence.scope.profile_dir)


@pytest.mark.asyncio
@pytest.mark.parametrize('source, identity, warns', [
    ('desktop', (None, None, None), False),
    ('local', (None, None, None), True),
    ('tui', (None, None, None), True),
    ('desktop', ('foreign-route', None, None), True),
    ('desktop', (None, 'foreign-chat', None), True),
    ('desktop', (None, None, 'foreign-user'), True),
])
async def test_unrouted_desktop_receipt_refuses_without_warning_spam(
        tmp_path, monkeypatch, caplog, source, identity, warns):
    from gateway.session_local import create_local_session
    from gateway.session_local_recovery import recover_local_sessions, restore_local_session
    from persistence_assembly import close_stores_under
    from tests.fixtures.storage_holder import policy_key, raw_holder
    from tests.gateway.test_local_receipt_untracked_compression import _owner

    authority, connection = await _owner(tmp_path, monkeypatch, 'legacy-desktop')
    try:
        ref = create_local_session(authority, connection.actor, {
            'request_id': 'legacy-desktop', 'source': 'gui', 'cwd': str(tmp_path),
            'model': 'm', 'toolsets': [],
        })
        sid = ref.session_id
        store = authority.persistence
        receipt = store.state_meta.get(policy_key(sid))
        raw_holder(store)._write_sql(
            'UPDATE sessions SET source=?, session_key=?, chat_id=?, user_id=? WHERE id=?',
            (source, *identity, sid))
        authority.sessions.pop(sid)

        # Both boot recovery and explicit touches retry retained legacy receipts.
        with caplog.at_level(logging.WARNING, logger='gateway.session_local_recovery'):
            for _ in range(3):
                await asyncio.to_thread(recover_local_sessions, authority)
                with pytest.raises(AuthorityRefusal, match='storage_unavailable'):
                    restore_local_session(authority, sid)
        warnings = [r.getMessage() for r in caplog.records
                    if r.name == 'gateway.session_local_recovery' and r.levelno >= logging.WARNING]
        assert len(warnings) == (6 if warns else 0), warnings
        assert all('stored identity mismatch' in message for message in warnings)
        assert sid not in authority.sessions  # No identity check or publication is bypassed.
        assert store.state_meta.get(policy_key(sid)) == receipt  # No destructive quarantine.
    finally:
        await connection.close()
        close_stores_under(authority.persistence.scope.profile_dir)
