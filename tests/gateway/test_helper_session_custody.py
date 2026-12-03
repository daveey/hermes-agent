"""Independent gateway helpers must not publish identity into another turn's tools."""

from concurrent.futures import ThreadPoolExecutor
from contextvars import copy_context
import json
import os
from threading import Barrier

import pytest

from agent.agent_init_session import _publish_session_id as publish_session_id
from gateway import session_context as sc
from terminal_backends.local import build_subprocess_env
from tui_gateway import server


@pytest.fixture(autouse=True)
def isolated_identity(monkeypatch):
    monkeypatch.setattr(sc, "_session_context_engaged", False)
    monkeypatch.setenv("HERMES_SESSION_ID", "launch-session")
    tokens = [(var, var.set(sc._UNSET)) for var in sc._VAR_MAP.values()]
    try:
        yield
    finally:
        for var, token in reversed(tokens):
            var.reset(token)


def native_identity():
    from tools.kanban_tools import _stamp_worker_session_metadata

    return _stamp_worker_session_metadata("t_fixture", {})["worker_session_id"]


def test_ended_independent_helper_preserves_parent_native_identity(monkeypatch):
    monkeypatch.setenv("HERMES_KANBAN_TASK", "t_fixture")
    sc.set_session_vars(session_key="parent-route", session_id="parent-session")
    monkeypatch.setattr(server, "_sessions", {})

    def construct(sid, key, **kwargs):
        publish_session_id(key)
        assert sc.get_session_env("HERMES_SESSION_ID") == "helper-session"
        assert native_identity() == "helper-session"
        assert build_subprocess_env(base={})["HERMES_SESSION_ID"] == "helper-session"
        return object()

    monkeypatch.setattr(server, "_make_agent", construct)
    with ThreadPoolExecutor(max_workers=1) as pool:
        helper_context = copy_context()
        pool.submit(
            helper_context.run, server._make_agent_in_context, "helper-ui", "helper-session",
        ).result(timeout=10)
        assert helper_context.run(sc.get_session_env, "HERMES_SESSION_ID") == ""

    assert os.environ["HERMES_SESSION_ID"] == "launch-session"
    assert sc.get_session_env("HERMES_SESSION_ID") == "parent-session"
    assert native_identity() == "parent-session"
    assert build_subprocess_env(base={})["HERMES_SESSION_ID"] == "parent-session"


def test_concurrent_independent_sessions_keep_native_and_subprocess_identity(monkeypatch):
    monkeypatch.setenv("HERMES_KANBAN_TASK", "t_fixture")
    barrier = Barrier(3)

    def run(sid):
        tokens = sc.set_session_vars(session_key=sid, session_id=sid)
        try:
            publish_session_id(sid + "-tip")
            barrier.wait(timeout=10)
            return (native_identity(), build_subprocess_env(base={})["HERMES_SESSION_ID"])
        finally:
            sc.clear_session_vars(tokens)

    with ThreadPoolExecutor(max_workers=3) as pool:
        futures = [pool.submit(run, sid) for sid in ["parent", "helper", "other"]]
        assert [f.result(timeout=10) for f in futures] == [
            (sid + "-tip", sid + "-tip") for sid in ["parent", "helper", "other"]
        ]
    assert os.environ["HERMES_SESSION_ID"] == "launch-session"


def test_standalone_publication_and_rotation_still_export_environment():
    publish_session_id("standalone")
    assert os.environ["HERMES_SESSION_ID"] == "standalone"
    publish_session_id("compressed-tip")
    assert os.environ["HERMES_SESSION_ID"] == "compressed-tip"
    assert sc.get_session_env("HERMES_SESSION_ID") == "compressed-tip"


def test_engaged_latch_prevents_unbound_helper_republishing_after_clear():
    tokens = sc.set_session_vars(session_key="finished", session_id="finished")
    sc.clear_session_vars(tokens)
    with ThreadPoolExecutor(max_workers=1) as pool:
        pool.submit(publish_session_id, "late-helper").result(timeout=10)
    assert os.environ["HERMES_SESSION_ID"] == "launch-session"
    assert sc.get_session_env("HERMES_SESSION_ID") == ""


def test_native_stamp_does_not_claim_foreign_task_or_revive_cleared_identity(monkeypatch):
    from tools.kanban_tools import _stamp_worker_session_metadata

    monkeypatch.setenv("HERMES_KANBAN_TASK", "t_fixture")
    tokens = sc.set_session_vars(session_key="helper", session_id="helper")
    assert _stamp_worker_session_metadata("t_other", {"proof": True}) == {"proof": True}
    sc.clear_session_vars(tokens)
    assert _stamp_worker_session_metadata("t_fixture", {"proof": True}) == {"proof": True}


def test_native_aurora_heartbeat_keeps_exact_lease_fence_after_helper(monkeypatch):
    from hermes_cli import kanban_aurora_tools as kat
    from hermes_cli.control_plane import ControlPlaneError
    from tools.kanban_tools import _handle_heartbeat

    monkeypatch.setenv("HERMES_AURORA_KANBAN", "1")
    monkeypatch.setenv("HERMES_CONTROL_PLANE_URL", "http://127.0.0.1:8780")
    monkeypatch.setenv("HERMES_CONTROL_PLANE_RUN_ID", "fixture-run")
    monkeypatch.setenv("HERMES_CONTROL_PLANE_LEASE_TOKEN", "fixture-lease")
    monkeypatch.setenv("HERMES_CONTROL_PLANE_CARD_ID", "t_fixture")
    sc.set_session_vars(session_key="parent", session_id="parent")
    calls = []

    class FakeClient:
        def __init__(self, *args, **kwargs):
            pass

        def lease_heartbeat(self, run_id, lease_token, *, lease_ttl_seconds=90, session_id=None):
            calls.append((run_id, lease_token, lease_ttl_seconds, session_id))
            raise ControlPlaneError("fixture stale lease", status=409)

    monkeypatch.setattr(kat, "ControlPlaneClient", FakeClient)
    with ThreadPoolExecutor(max_workers=1) as pool:
        pool.submit(publish_session_id, "ended-helper").result(timeout=10)
    result = json.loads(_handle_heartbeat({"task_id": "t_fixture"}))
    assert result["ok"] is False
    assert result["status"] == 409
    assert calls == [("fixture-run", "fixture-lease", 90, "parent")]
    assert os.environ["HERMES_SESSION_ID"] == "launch-session"
    assert sc.get_session_env("HERMES_SESSION_ID") == "parent"
