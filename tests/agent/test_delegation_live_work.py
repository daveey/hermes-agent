"""Detached work remains visible to restart callers after its parent turn ends."""

import json
import threading

import pytest

from agent.subagents import background as ad
from hermes_cli import backend_retirement
from hermes_cli.web_server_idle_proof import idle_proof
from hermes_constants import get_hermes_home
from tests.waiting import wait_until
from tui_gateway import turn_marker


@pytest.fixture
def running_unit(monkeypatch):
    ad._reset_for_tests()
    fence = backend_retirement.RetirementFence()
    monkeypatch.setattr(backend_retirement, "retirement", fence)
    monkeypatch.setattr(ad, "_ensure_stale_monitor", lambda: None)
    entered, release = threading.Event(), threading.Event()

    def runner():
        entered.set()
        assert release.wait(30)
        return {"summary": "finished"}

    handle = ad.dispatch_async_delegation(
        goal="bounded fixture", context=None, toolsets=None, role="leaf", model=None,
        session_key="parent", runner=runner, progress_fn=lambda: ("unchanged", False))
    assert handle["status"] == "dispatched"
    assert entered.wait(10)
    try:
        yield handle["delegation_id"], fence, release
    finally:
        release.set()
        if ad._executor is not None:
            ad._executor.shutdown(wait=True)
        ad._reset_for_tests()


def markers():
    path = get_hermes_home() / "desktop" / "interrupted_turns.json"
    return json.loads(path.read_text()) if path.exists() else {}


def test_detached_unit_is_visible_to_strict_restart_and_idle_endpoint(running_unit):
    uid, fence, release = running_unit
    # The external strict pause reader counts live writer markers, and refuses
    # those not auto-continuable. There is deliberately no parent turn here.
    (key, marker), = markers().items()
    assert uid in key
    assert marker["kind"] == "async_delegation"
    assert turn_marker.marker_writer_state(marker) == "alive"
    assert marker["auto_continue"] is False
    assert "prompt" not in marker and "goal" not in marker
    assert turn_marker.read_turn_marker(get_hermes_home(), key) is None
    assert idle_proof()["idle"] is False
    assert fence.prepare()["ok"] is False
    release.set()
    assert wait_until(lambda: fence.active_count() == 0, timeout=10)
    assert markers() == {}
    assert idle_proof()["idle"] is True
    assert fence.prepare()["ok"] is True


def test_stalled_unit_reports_terminal_result_then_releases_busy_fences(running_unit, caplog):
    uid, fence, release = running_unit
    with ad._records_lock:
        record = ad._records[uid]
        record.update(_progress_token="unchanged", _progress_ts=100.0)
        stalled, expired, _ = ad._sweep_stale_locked(100.0 + ad._STALE_IDLE_SECONDS)
    assert stalled and not expired
    assert fence.active_count() == 1
    with ad._records_lock:
        _, expired, _ = ad._sweep_stale_locked(100.0 + ad._STALE_IDLE_SECONDS + ad._STALL_GRACE_SECONDS - 1)
        assert not expired
        _, expired, _ = ad._sweep_stale_locked(100.0 + ad._STALE_IDLE_SECONDS + ad._STALL_GRACE_SECONDS)
    assert expired == [uid]
    ad._finish_expired_delegation(uid)
    assert ad._records[uid]["status"] == "stalled"
    assert "force-finalized as stalled" in caplog.text
    assert markers() == {}
    assert fence.active_count() == 0
    assert idle_proof()["idle"] is True
    # A late worker must not decrement twice or publish a second terminal result.
    release.set()
    ad._executor.shutdown(wait=True)
    assert fence.active_count() == 0
    assert ad._records[uid]["status"] == "stalled"


def test_activity_markers_do_not_evict_recovery_markers_or_age_out(monkeypatch):
    home = get_hermes_home()
    turn_marker.record_delegation_start(home, "deleg_fixture")
    for i in range(turn_marker._MAX_ENTRIES + 2):
        turn_marker.record_turn_start(home, f"session-{i}", "recover me")
    before = markers()
    delegation = {k: v for k, v in before.items() if v.get("kind") == "async_delegation"}
    assert len(delegation) == 1
    monkeypatch.setattr(turn_marker.time, "time", lambda: next(iter(delegation.values()))["started_at"] + 2 * turn_marker._MAX_AGE_SECS)
    turn_marker.record_turn_start(home, "later", "another turn")
    assert all(markers().get(k) == v for k, v in delegation.items())
    turn_marker.clear_turn_marker(home, next(iter(delegation)), owner_only=True)
    assert not any(v.get("kind") == "async_delegation" for v in markers().values())


def test_superseded_watchdog_and_http_idle_wait_for_detached_unit(running_unit, monkeypatch):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from hermes_cli import web_server_skew_exit as skew
    from hermes_cli.web_routers import status
    from types import SimpleNamespace

    _, fence, release = running_unit
    monkeypatch.setattr(status, "_require_token", lambda request: None)
    monkeypatch.setattr(skew, "_release_draining_idle_leases", lambda: None)
    monkeypatch.setattr(skew, "_retire_host_loops", lambda *args: None)
    monkeypatch.setattr(skew, "SUPERSEDED_BUSY_POLL_S", 0)
    app = FastAPI()
    app.include_router(status.router)
    server = SimpleNamespace(should_exit=False)

    def observe():
        worker = skew.start_superseded_watchdog(
            server, port=9150, superseded=lambda port: True, fence=fence,
            skew_fn=lambda: None, max_polls=2, poll_s=0,
            drain_min_s=0, drain_cap_s=0)
        worker.join(10)
        assert not worker.is_alive()

    try:
        with TestClient(app) as client:
            assert client.get("/api/health/idle").json()["idle"] is False
            assert client.post("/api/health/retirement", json={"action": "prepare"}).json()["ok"] is False
            observe()
            assert not server.should_exit
            release.set()
            assert wait_until(lambda: fence.active_count() == 0, timeout=10)
            assert client.get("/api/health/idle").json()["idle"] is True
            observe()
            assert server.should_exit
    finally:
        skew._DRAINING.clear()
        skew._ALWAYS_ON_PORT = None


def test_transcript_append_not_activity_heartbeat_renews_stall_bound(running_unit, tmp_path):
    uid, _, _ = running_unit
    path = tmp_path / "child.log"
    path.write_text("started\n")
    with ad._records_lock:
        record = ad._records[uid]
        record.update(task_transcripts={"0": str(path)}, _progress_ts=100.0)
        ad._sweep_stale_locked(100.0)
        # A tool transition/stream heartbeat without transcript bytes cannot renew it.
        record["progress_fn"] = lambda: ("heartbeat changed", False)
        assert ad._sweep_stale_locked(100.0 + ad._STALE_IDLE_SECONDS - 1)[0] == []
    with path.open("a") as stream:
        stream.write("made progress\n")
    with ad._records_lock:
        assert ad._sweep_stale_locked(100.0 + ad._STALE_IDLE_SECONDS)[0] == []
        assert record["_progress_ts"] == 100.0 + ad._STALE_IDLE_SECONDS
        stalled, _, _ = ad._sweep_stale_locked(100.0 + 2 * ad._STALE_IDLE_SECONDS)
    assert stalled[0][0] == uid


def test_marker_failure_refuses_dispatch_without_leaking_reservation(monkeypatch):
    from agent.subagents import lifecycle

    fence = backend_retirement.RetirementFence()
    monkeypatch.setattr(backend_retirement, "retirement", fence)

    def unavailable(*args):
        raise OSError("marker store unavailable")

    monkeypatch.setattr(lifecycle, "record_delegation_start", unavailable)
    with pytest.raises(OSError, match="marker store unavailable"):
        ad.dispatch_async_delegation(
            goal="must not run", context=None, toolsets=None, role="leaf", model=None,
            session_key="parent", runner=lambda: pytest.fail("unpublished work ran"))
    assert fence.active_count() == 0
    assert ad.active_count() == 0


@pytest.mark.parametrize("failure", ["persist", "executor", "lease", "submit"])
def test_dispatch_failure_cleans_all_live_work(monkeypatch, failure):
    fence = backend_retirement.RetirementFence()
    monkeypatch.setattr(backend_retirement, "retirement", fence)
    monkeypatch.setattr(ad, "_new_delegation_id", lambda: "deleg_unscheduled_fixture")

    def fail(*args):
        raise RuntimeError("fixture scheduling failure")

    if failure == "persist":
        monkeypatch.setattr(ad, "_persist_dispatch", fail)
    elif failure == "executor":
        monkeypatch.setattr(ad, "_get_executor", fail)
    elif failure == "lease":
        from approval import notify_lease
        monkeypatch.setattr(notify_lease, "acquire", fail)
    else:
        from types import SimpleNamespace
        monkeypatch.setattr(ad, "_get_executor", lambda count: SimpleNamespace(submit=fail))
    try:
        result = ad.dispatch_async_delegation(
            goal="must not run", context=None, toolsets=None, role="leaf", model=None,
            session_key="parent", runner=lambda: pytest.fail("unscheduled work ran"))
        assert failure == "submit" and result["status"] == "rejected"
    except RuntimeError as exc:
        assert failure != "submit" and "fixture scheduling failure" in str(exc)
    assert markers() == {}
    assert fence.active_count() == 0
    assert ad.active_count() == 0
    assert ad.get_durable_delegation("deleg_unscheduled_fixture") is None


def test_worker_return_does_not_release_while_monitor_publishes(running_unit, monkeypatch):
    uid, fence, release = running_unit
    publishing, finish_publication = threading.Event(), threading.Event()
    real_push = ad._push_completion_event

    def blocked_push(*args):
        publishing.set()
        assert finish_publication.wait(10)
        return real_push(*args)

    monkeypatch.setattr(ad, "_push_completion_event", blocked_push)
    with ad._records_lock:
        ad._records[uid]["status"] = "stalling"
    monitor = threading.Thread(target=ad._finish_expired_delegation, args=(uid,))
    monitor.start()
    try:
        assert publishing.wait(10)
        release.set()
        ad._executor.shutdown(wait=True)
        assert ad._records[uid]["status"] == "finalizing"
        assert fence.active_count() == 1
        assert markers()
    finally:
        finish_publication.set()
        monitor.join(10)
    assert not monitor.is_alive()
    assert ad._records[uid]["status"] == "stalled"
    assert fence.active_count() == 0
    assert markers() == {}


def test_missing_progress_sampler_still_has_a_stall_bound(running_unit):
    uid, _, _ = running_unit
    with ad._records_lock:
        record = ad._records[uid]
        record.update(progress_fn=None, _progress_token=None, _progress_ts=100.0)
        stalled, _, _ = ad._sweep_stale_locked(100.0 + ad._STALE_IDLE_SECONDS)
    assert stalled[0][0] == uid


def test_work_release_uses_captured_home_and_keeps_sibling_marker(tmp_path, monkeypatch):
    from agent.subagents.lifecycle import DelegationWork
    from hermes_constants import set_hermes_home_override, reset_hermes_home_override

    home = get_hermes_home()
    first, second = DelegationWork(home, "first"), DelegationWork(home, "second")
    try:
        token = set_hermes_home_override(tmp_path / "other")
        try:
            first.release()
            first.release()
        finally:
            reset_hermes_home_override(token)
        assert list(markers()) == ["async-delegation:second"]
    finally:
        first.release()
        second.release()
    assert markers() == {}


def test_unreadable_marker_store_is_not_overwritten():
    home = get_hermes_home()
    path = home / "desktop" / "interrupted_turns.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("{broken")
    with pytest.raises(ValueError):
        turn_marker.record_delegation_start(home, "refused")
    assert path.read_text() == "{broken"

