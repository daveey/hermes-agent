"""Regression tests for macOS oneshot worker-runtime --idle-exit lifecycle hardening."""
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from gateway.run_idle_exit import _ledger_busy, _store_gates_busy, busy_reason
from gateway.session_completion_notes import _closed_by_user, _wakes_unviewed_parent
from gateway.session_settlement_recovery import settle_and_deliver
from persistence.core.errors import CorruptStoreError, DeletedWalGeneration, StoreReplaced


def test_oneshot_session_treats_unviewed_background_completion_as_closed():
    row = SimpleNamespace(source="oneshot", ended_at=1.0, end_reason="kanban_wait")
    store = SimpleNamespace(sessions=SimpleNamespace(get=lambda sid: row))
    authority = SimpleNamespace(profile_id="/tmp/ephemeral-home", pending_closes={}, persistence=store)
    live = SimpleNamespace(unattended_wakes=0)
    with patch("agent.subagents.background.refused_for_session", return_value=False), patch(
        "gateway.session_viewer_close._physical_target", side_effect=lambda auth, sid: sid
    ):
        assert _closed_by_user(authority, "local-oneshot-1") is True
        assert _wakes_unviewed_parent(authority, "local-oneshot-1", live, {"resumes_parent": True}) is False


def test_interactive_recoverable_session_still_wakes_unviewed_parent():
    row = SimpleNamespace(source="cli", ended_at=1.0, end_reason="agent_close")
    store = SimpleNamespace(sessions=SimpleNamespace(get=lambda sid: row))
    authority = SimpleNamespace(profile_id="/tmp/home", pending_closes={}, persistence=store)
    live = SimpleNamespace(unattended_wakes=0)
    with patch("agent.subagents.background.refused_for_session", return_value=False), patch(
        "gateway.session_viewer_close._physical_target", side_effect=lambda auth, sid: sid
    ):
        assert _closed_by_user(authority, "local-cli-1") is False
        assert _wakes_unviewed_parent(authority, "local-cli-1", live, {"resumes_parent": True}) is True


@pytest.mark.parametrize("exc_cls", [DeletedWalGeneration, StoreReplaced, CorruptStoreError])
@pytest.mark.asyncio
async def test_settle_and_deliver_pauses_instead_of_spinning_on_deleted_or_corrupt_store(exc_cls):
    paused = []

    def fail_finish(*args, **kwargs):
        raise exc_cls("ephemeral state.db deleted")

    def fail_mark_unknown(*args, **kwargs):
        raise exc_cls("ephemeral state.db deleted")

    store = SimpleNamespace(
        admissions=SimpleNamespace(mark_unknown=fail_mark_unknown),
    )
    event_stream = SimpleNamespace(lock=__import__("threading").RLock(), execution={"gen": 2})
    live = SimpleNamespace(
        route="local:local-ephemeral",
        settling={},
        event_stream=event_stream,
        controls=SimpleNamespace(snapshot=lambda *a: None),
    )
    ref = SimpleNamespace(session_id="local-ephemeral")
    authority = SimpleNamespace(
        epoch=1,
        persistence=store,
        pending_results={},
        pending_stops={},
        pending_stop_causes={},
        pending_steers={},
        pending_deliveries={},
        adopted={},
        deferred_resets={},
        steer_transfers={},
        sessions={"local-ephemeral": live},
        _pause=lambda r, reason: paused.append((r.session_id, reason)),
        _publish_pending=lambda r: None,
    )
    row = {
        "admission_id": "adm-1",
        "target_session_id": "local-ephemeral",
        "generation": 2,
        "request_id": "req-1",
    }

    async def immediate_track(_authority, coro):
        return await coro

    async def noop_fire(_authority, _admission_id):
        return None

    with patch("gateway.session_results.prepare_result", return_value={}), patch(
        "gateway.session_results.finish_result", side_effect=fail_finish
    ), patch("gateway.session_runtime_workers.track_mutation", side_effect=immediate_track), patch(
        "gateway.session_settlement_recovery.drop_producer_turn"
    ), patch("gateway.session_ingress.fire_post_delivery", side_effect=noop_fire):
        result = await settle_and_deliver(authority, live, ref, row, "done", "completed")

    assert result is False
    assert event_stream.execution == {}
    assert paused == [("local-ephemeral", "unknown_execution")]


def test_ledger_busy_skips_deleted_ephemeral_store_on_store_replaced(tmp_path):
    deleted_home = tmp_path / "deleted-worker-home"
    deleted_home.mkdir()
    live_home = tmp_path / "live-home"
    live_home.mkdir()
    (live_home / "state.db").write_bytes(b"sqlite")

    def fail_replaced(**kwargs):
        raise DeletedWalGeneration("deleted wal")

    deleted_store = SimpleNamespace(
        admissions=SimpleNamespace(has_pending=fail_replaced),
        worker_executions=SimpleNamespace(has_live_worker=lambda: False),
    )
    clean_store = SimpleNamespace(
        admissions=SimpleNamespace(has_pending=lambda **kw: False),
        worker_executions=SimpleNamespace(has_live_worker=lambda: False),
    )
    deleted_auth = SimpleNamespace(profile_id=str(deleted_home), persistence=deleted_store, hosted_room_service=None)
    clean_auth = SimpleNamespace(profile_id=str(live_home), persistence=clean_store, hosted_room_service=None)

    with patch("gateway.session_authorities.all_authorities", return_value=[deleted_auth, clean_auth]):
        assert _ledger_busy(SimpleNamespace()) is None

    # Full busy_reason() and _store_gates_busy() must also skip deleted_home instead of failing closed in _gate().
    gate_probed = []
    with patch("gateway.run_idle_gates._profile_session_db_probe", side_effect=lambda h: gate_probed.append(h) or None):
        assert _store_gates_busy([deleted_home]) is None
    assert gate_probed == []

    runner = SimpleNamespace(
        _idle_exit_clients=0,
        _idle_exit_last_activity=0.0,
        session_ticket_store=None,
        _draining=False,
        _running=True,
        _active_work_count=lambda: 0,
        _scale_to_zero_has_live_background_work=lambda: False,
        adapters={},
        _profile_adapters={},
        _profile_failed_platforms={},
        _failed_platforms={},
        config=SimpleNamespace(platforms={}),
        session_authorities=None,
    )
    with patch("gateway.session_authorities.all_authorities", return_value=[deleted_auth, clean_auth]), patch(
        "gateway.run._cron_tick_profile_homes", return_value=[]
    ), patch("gateway.run_idle_exit._kanban_busy", return_value=None), patch(
        "gateway.run_idle_exit._store_gates_busy", side_effect=lambda homes: gate_probed.extend(homes) or None
    ):
        assert busy_reason(runner, window=0.0) is None
    assert gate_probed == [live_home]

    replaced_live_auth = SimpleNamespace(profile_id=str(live_home), persistence=deleted_store, hosted_room_service=None)
    with patch("gateway.session_authorities.all_authorities", return_value=[replaced_live_auth]):
        with pytest.raises(StoreReplaced):
            _ledger_busy(SimpleNamespace())
