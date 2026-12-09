"""Aurora ordinary-comment delivery: ownership, retry and echo controls."""
from types import SimpleNamespace
import json

import pytest

from agent.interrupt_control import InterruptControlMixin
from hermes_cli import control_plane, kanban_aurora_tools as ka
from tools import kanban_tools as kt
from tests.tools import test_kanban_tools_aurora as helpers


aurora_server = helpers.aurora_server
no_sqlite = helpers.no_sqlite


@pytest.fixture
def comment_worker(aurora_server, monkeypatch, no_sqlite):
    monkeypatch.setenv("HERMES_AURORA_KANBAN", "1")
    monkeypatch.setenv("HERMES_CONTROL_PLANE_URL", aurora_server.url)
    monkeypatch.setenv("HERMES_CONTROL_PLANE_CARD_ID", "t_aaa")
    monkeypatch.setenv("HERMES_CONTROL_PLANE_RUN_ID", aurora_server.run_id)
    monkeypatch.setenv("HERMES_CONTROL_PLANE_LEASE_TOKEN", aurora_server.lease_token)
    monkeypatch.setattr(ka, "_OWN_COMMENT_IDS", {})
    clock = [100.0]
    monkeypatch.setattr(ka, "time", SimpleNamespace(monotonic=lambda: clock[0]))
    aurora_server.runs = [{"id": aurora_server.run_id, "worker_id": "pool-worker", "started_at": "2026-12-09T09:00:00+00:00"}]
    aurora_server.comments = [("t_aaa", {
        "id": 1, "author": "default", "author_kind": "agent", "body": "operator note",
        "created_at": "2026-12-09T09:00:01+00:00",
    })]
    return aurora_server, InterruptControlMixin(), clock


def test_retry_dedup_throttle_and_delegate(comment_worker, monkeypatch):
    from agent.delegation_context import delegated_child_context

    server, agent, clock = comment_worker
    with delegated_child_context():
        assert kt.inject_new_comments_from_env(agent) is False
    assert server.requests == []
    original = agent.steer
    monkeypatch.setattr(agent, "steer", lambda text: False)
    assert kt.inject_new_comments_from_env(agent) is False
    before = len(server.requests)
    assert kt.inject_new_comments_from_env(agent) is False
    assert len(server.requests) == before
    clock[0] += 6
    monkeypatch.setattr(agent, "steer", original)
    assert kt.inject_new_comments_from_env(agent) is True
    assert "operator note" in agent._drain_pending_steer()
    clock[0] += 6
    assert kt.inject_new_comments_from_env(agent) is False
    assert agent._drain_pending_steer() is None
    with ka._COMMENT_POLL_LOCK:
        clock[0] += 6
        before = len(server.requests)
        assert kt.inject_new_comments_from_env(agent) is False
        assert len(server.requests) == before


@pytest.mark.parametrize("change", ["missing_run", "foreign_run", "foreign_card", "ended", "no_lease", "read_error"])
def test_refusals_preserve_delivery(comment_worker, monkeypatch, change):
    server, agent, clock = comment_worker
    original = ka.ControlPlaneClient.get_card_detail
    def fail(*a):
        raise control_plane.ControlPlaneError("unavailable")

    changes = {
        "no_lease": lambda: monkeypatch.delenv("HERMES_CONTROL_PLANE_LEASE_TOKEN"),
        "missing_run": lambda: setattr(server, "runs", []),
        "foreign_run": lambda: server.cards["t_aaa"].update(current_run_id="another-run"),
        "foreign_card": lambda: server.cards["t_aaa"].update(id="another-card"),
        "ended": lambda: server.cards["t_aaa"].update(status="done"),
        "read_error": lambda: monkeypatch.setattr(ka.ControlPlaneClient, "get_card_detail", fail),
    }
    changes[change]()
    assert kt.inject_new_comments_from_env(agent) is False
    assert agent._drain_pending_steer() is None
    server.cards["t_aaa"].update(id="t_aaa", status="running", current_run_id=server.run_id)
    server.runs = [{"id": server.run_id, "worker_id": "pool-worker", "started_at": "2026-12-09T09:00:00+00:00"}]
    monkeypatch.setenv("HERMES_CONTROL_PLANE_LEASE_TOKEN", server.lease_token)
    if change == "read_error":
        monkeypatch.setattr(ka.ControlPlaneClient, "get_card_detail", original)
    clock[0] += 6
    assert kt.inject_new_comments_from_env(agent) is True


def test_skips_own_ids_not_same_profile_operator(comment_worker):
    server, agent, _clock = comment_worker
    cli = control_plane.ControlPlaneClient(server.url)
    out = json.loads(ka.try_tool_dispatch("kanban_comment", {"body": "my own update"}, actor="default", client=cli))
    own_id = out["comment"]["id"]
    assert own_id == 2
    server.comments[-1][1].update(id=own_id, created_at="2026-12-09T09:00:02+00:00")
    for ident, author, kind, body in [
        (3, "worker:pool-worker", "agent", "daemon update"),
        (4, "system", "system", "housekeeping"),
        (5, "default", "human", "[directive #3] handled by daemon"),
        (6, "default", "human", "  "),
        (7, "default", "human", "at claim boundary"),
    ]:
        server.comments.append(("t_aaa", dict(id=ident, author=author, author_kind=kind, body=body,
            created_at="2026-12-09T09:00:00+00:00" if ident == 7 else "2026-12-09T09:00:02+00:00")))
    assert kt.inject_new_comments_from_env(agent) is True
    note = agent._drain_pending_steer()
    assert "operator note" in note
    for omitted in ("my own update", "daemon update", "housekeeping", "handled by daemon", "at claim boundary"):
        assert omitted not in note
    assert agent._aurora_comment_poll[-1] == 7


def test_new_notes_new_agent_run_and_malformed_read(comment_worker):
    server, agent, clock = comment_worker
    assert kt.inject_new_comments_from_env(agent) is True
    assert agent._drain_pending_steer()
    server.comments.append(("t_aaa", dict(id=2, author="operator", body="next note", author_kind="human",
        created_at="not-a-date")))
    clock[0] += 6
    assert kt.inject_new_comments_from_env(agent) is False
    assert agent._aurora_comment_poll[-1] == 1
    server.comments[-1][1]["created_at"] = "2026-12-09T09:00:02+00:00"
    clock[0] += 6
    assert kt.inject_new_comments_from_env(agent) is True
    assert "next note" in agent._drain_pending_steer()
    fresh = InterruptControlMixin()
    assert kt.inject_new_comments_from_env(fresh) is True  # no process-global cursor theft
    assert "next note" in fresh._drain_pending_steer()
    # Same agent rebound to a new run cannot reuse the old ID watermark or throttle.
    server.run_id = "new-run"
    server.cards["t_aaa"]["current_run_id"] = server.run_id
    server.runs[0]["id"] = server.run_id
    import os
    from unittest.mock import patch
    with patch.dict(os.environ, HERMES_CONTROL_PLANE_RUN_ID=server.run_id):
        assert kt.inject_new_comments_from_env(agent) is True
    assert "next note" in agent._drain_pending_steer()


def test_own_comment_receipts_bounded_and_runless_write_unchanged(comment_worker, monkeypatch):
    server, _agent, _clock = comment_worker
    cli = control_plane.ControlPlaneClient(server.url)
    for index in range(64):
        ka._OWN_COMMENT_IDS[("old-card", str(index))] = {index}
    assert ka.try_tool_dispatch("kanban_comment", {"body": "own"}, actor="default", client=cli)
    assert len(ka._OWN_COMMENT_IDS) == 64
    assert ("old-card", "0") not in ka._OWN_COMMENT_IDS
    before = dict(ka._OWN_COMMENT_IDS)
    monkeypatch.delenv("HERMES_CONTROL_PLANE_RUN_ID")
    assert ka.try_tool_dispatch("kanban_comment", {"body": "operator"}, actor="default", client=cli)
    assert ka._OWN_COMMENT_IDS == before


def test_activity_poll_is_nonblocking_single_flight_and_scoped(comment_worker, monkeypatch):
    import threading
    from agent.delegation_context import delegated_child_context

    _server, agent, _clock = comment_worker
    entered, release = threading.Event(), threading.Event()
    original = ka.ControlPlaneClient.get_card_detail
    def delayed(client, tid):
        entered.set()
        assert release.wait(5)
        return original(client, tid)
    monkeypatch.setattr(ka.ControlPlaneClient, "get_card_detail", delayed)
    try:
        with delegated_child_context():
            ka.schedule_worker_comments(agent)
        assert not hasattr(agent, "_aurora_comment_thread")
        ka.schedule_worker_comments(agent)  # must return before the blocked HTTP read
        thread = agent._aurora_comment_thread
        assert entered.wait(5)
        ka.schedule_worker_comments(agent)
        assert agent._aurora_comment_thread is thread
    finally:
        release.set()
        if hasattr(agent, "_aurora_comment_thread"):
            agent._aurora_comment_thread.join(5)
    assert not thread.is_alive()
    assert "operator note" in agent._drain_pending_steer()
    ka.schedule_worker_comments(agent)
    assert agent._aurora_comment_thread is thread  # six-second schedule throttle


def test_published_own_comment_waiting_for_post_ack_cannot_self_steer(comment_worker, monkeypatch):
    import threading

    server, agent, _clock = comment_worker
    server.comments.clear()
    visible, release = threading.Event(), threading.Event()
    cli = control_plane.ControlPlaneClient(server.url)
    original = cli.comment
    def delayed(*a, **kw):
        reply = original(*a, **kw)
        server.comments[-1][1].update(id=reply["comment"]["id"], created_at="2026-12-09T09:00:01+00:00")
        visible.set()
        assert release.wait(5)
        return reply
    monkeypatch.setattr(cli, "comment", delayed)
    results = []
    writer = threading.Thread(target=lambda: results.append(ka.try_tool_dispatch(
        "kanban_comment", {"body": "own committed note"}, actor="default", client=cli)))
    writer.start()
    try:
        assert visible.wait(5)
        assert kt.inject_new_comments_from_env(agent) is False
        assert agent._drain_pending_steer() is None
    finally:
        release.set()
        writer.join(5)
    assert not writer.is_alive() and results
    assert json.loads(results[0])["ok"]
    assert kt.inject_new_comments_from_env(agent) is False
    assert agent._drain_pending_steer() is None
