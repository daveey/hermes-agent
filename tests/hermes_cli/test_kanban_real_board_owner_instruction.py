"""Actual tool/CLI against disposable real Board, including ten counted reviewer leases.

Opt in with HERMES_TEST_BOARD_SOURCE. Fixtures are not a production live proof.
"""
import json
import os
from pathlib import Path
import subprocess
import sys
import time

import pytest

from agent import origin_turn_custody as custody
from hermes_cli import kanban_db as kb, kanban_db_connect as kbc, kanban_db_sync as sync
from hermes_cli import kanban_origin, kanban_sync_client as client
from tests.hermes_cli import kanban_sync_support as support
from tests.hermes_cli import test_kanban_real_board_failure as real
from tests.hermes_cli import test_origin_turn_custody as native
from tests.hermes_cli import test_native_owner_release_cli as sockets
from tools import kanban_release_tools as tool, origin_cli_bridge as bridge
from tools.environments.local import build_subprocess_env
from tools.process_registry_ownership import capture_canonical_scope

board_peer = real.board_peer
admitted = native.admitted
GATEWAY = "failure-fixture"
QUOTE = "[stop_on=run_budget] ordinary disposable fixture is incomplete"


def seed_exhausted(hub, task):
    """Only real Board operations; no private table seeds or counterfeit counted runs."""
    counter = 0

    def send(op):
        result, = hub.ops("default", [op])["results"]
        assert result["status"] == "applied", result
        return result

    def up(table, uid, fields):
        nonlocal counter
        counter += 1
        return send({"op": "upsert", "client_op_id": sync.uuid7(), "table": table, "uid": uid,
                     "fields": fields, "hlc": f"{int(time.time() * 1000):013d}-{counter:04d}-fixture"})

    up("tasks", task, {"title": "owner release real Board fixture", "assignee": "default", "status": "ready", "created_at": 1000})
    up("task_chat_links", sync.uuid7(), {"task_id": task, "chat_gateway": GATEWAY, "chat_profile": "default",
        "chat_session": "chat-1", "kind": "created", "released": 0, "created_at": 1000})

    def stop():
        run = sync.uuid7()
        granted = hub.leases("default", {"action": "grant", "task": task, "run_uid": run, "ttl_s": 60})
        assert granted["status"] == "applied", granted
        send({"op": "retain", "client_op_id": sync.uuid7(), "task": task, "run_uid": run,
            "event_uid": sync.uuid7(), "expected_episode": None,
            "payload": {"version": 1, "summary": QUOTE, "reason": "scope_stopped", "next_step": "Owner decides",
                        "release_condition": "Explicit user instruction", "evidence": ["isolated fixture"]}})
        events = hub.snapshot_page("default", "task_events")["rows"]
        latest = [e for e in events if e["task_id"] == task and e["kind"] == "spend_budget_triaged"][-1]
        return latest.get("uid") or latest["id"]

    episode = stop()
    review = sync.uuid7()
    send({"op": "spend_review", "client_op_id": review, "task": task, "event_uid": review,
          "episode": episode, "verdict": "release", "reason": "unfinished fixture acceptance", "quote": QUOTE})
    for index in range(10):
        episode = stop()
        if index == 9:
            break
        # Existing scope-only owning agent renewal preserves the remaining private allowance.
        comment, event = sync.uuid7(), sync.uuid7()
        body = "Continue the disposable fixture within the existing reviewer allowance."
        up("task_comments", comment, {"task_id": task, "author": "default", "body": body, "created_at": int(time.time()) + 1})
        up("task_events", sync.uuid7(), {"task_id": task, "kind": "commented", "created_at": int(time.time()) + 1,
            "payload": json.dumps({"comment_uid": comment, "writer_kind": "agent", "writer_session": "chat-1"})})
        send({"op": "renew_scope", "client_op_id": event, "task": task, "event_uid": event, "episode": episode,
            "mandate_comment_uid": comment, "mandate_body": body, "payload": {"version": 1, "reason": "fixture setup",
                "actor_kind": "agent", "actor_session": "chat-1", "actor_profile": "default", "authority_kind": "chat"}})
        up("task_events", sync.uuid7(), {"task_id": task, "kind": "promoted_manual", "payload": "{}", "created_at": int(time.time())})
        up("tasks", task, {"status": "ready"})
    assert hub.reviewer_allowance("default", task)["allowance"]["remaining"] == 0
    return review


@pytest.mark.parametrize("entry", ["tool", "cli"])
def test_real_board_exhaustion_release_receipt_duplicate_and_admission(tmp_path, monkeypatch, board_peer, admitted, entry):
    _, hub = board_peer
    agent, state, lease = admitted
    monkeypatch.setattr(kanban_origin, "gateway_names", lambda: (GATEWAY, []))
    monkeypatch.setattr("agent.subagent_lifecycle.get_active_subagent_parent", lambda: agent)
    monkeypatch.setattr(client, "load_identity", lambda: hub.ident)
    agent._input_origin, agent._turn_author, agent._current_turn_id = "human", None, "turn-1"
    support.write_sync_config(tmp_path, True)
    conn = kbc.connect(tmp_path / "kanban.db")
    client.ensure_identity(conn, "default", GATEWAY)
    sync.set_mode(conn, "primary")
    monkeypatch.setenv("HERMES_KANBAN_DB", str(tmp_path / "kanban.db"))
    task = "t_" + sync.uuid7().replace("-", "")[-16:]
    seed_exhausted(hub, task)
    client.pull(conn, hub, "default", observers=True)
    text, uid = f"release {task}", sync.uuid7()
    state.append_message("chat-1", "user", text, message_uid=uid, timestamp=time.time() + 0.01,
                         turn_lease_holder=lease.holder)
    capture_canonical_scope(agent, {"message_uid": uid, "content": text})
    launch = None
    try:
        with custody.scope(lease):
            if entry == "cli":
                launch = sockets.launch(monkeypatch)

            def release(seen=None):
                if entry == "tool":
                    return json.loads(tool.handle({"task_id": task, **({"seen": seen} if seen else {})}))
                env = build_subprocess_env(scrub_secrets=True)
                env["PYTHONPATH"], env[bridge.ENV_KEY] = str(Path.cwd()), launch.locator
                cmd = [sys.executable, "-m", "hermes_cli.main", "kanban", "release", task, "--owner-message", "--json"]
                if seen:
                    cmd += ["--seen", str(seen)]
                result = subprocess.run(cmd, env=env, pass_fds=(launch.child_fd,), capture_output=True,
                                        text=True, timeout=30, check=False)
                assert result.returncode in (0, 2), (result.stdout, result.stderr)
                return json.loads(result.stdout)

            out = release()
            if out.get("refusal") == "budget_decision_unread":
                ids = out.get("unread", []) + out.get("unread_events", [])
                assert ids, out
                out = release(max(ids))  # exact items actually printed by the previous call, not permission
            assert out["ok"] and out["allowance_superseded"], out
            assert out["release_receipt"]["actor_kind"] == "agent"
            assert out["runs"] == 10 and out["execution_started"] is False
            duplicate = release()
            assert duplicate["ok"] and duplicate["release_receipt"] == out["release_receipt"], duplicate
            assert client.push(conn, hub, "default", GATEWAY, primary=True).rejected == 0
            client.pull(conn, hub, "default", observers=True)
            assert hub.reviewer_allowance("default", task)["allowance"] is None
            assert kb.get_task(conn, task).status == "ready"
            granted = hub.leases("default", {"action": "grant", "task": task, "run_uid": sync.uuid7(),
                "ttl_s": 60, "expected_reviewer_allowance": None})
            assert granted["status"] == "applied" and granted.get("reviewer_allowance") is None, granted
    finally:
        if launch:
            sockets.close(launch)
        conn.close()
