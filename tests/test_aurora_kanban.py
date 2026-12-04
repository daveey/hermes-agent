"""Unit and HTTP integration tests for hermes_cli.aurora_kanban (Stage B Kanban + Workers adapter)."""
from __future__ import annotations

if not __name__.startswith("tests."): raise ImportError("Use scripts/run_tests.sh; unittest discovery bypasses test isolation")  # unittest-discovery guard
import argparse
from datetime import UTC, datetime, timedelta
import hashlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import threading
from typing import Any

import pytest

from gateway import session_context
from hermes_cli import aurora_kanban as ak
from hermes_cli import aurora_kanban_dispatch as akd
from hermes_cli.control_plane import build_lease_complete_body

NOW_DT = datetime(2026, 11, 30, 8, 0, 0, tzinfo=UTC)
NOW_S = int(NOW_DT.timestamp())
NOW_MS = NOW_S * 1000


def _iso(offset_s: int = 0) -> str:
    return (NOW_DT + timedelta(seconds=offset_s)).isoformat()


def _sample_lanes() -> list[dict[str, Any]]:
    return [
        {
            "name": "default",
            "target_share_pct": 80,
            "daily_card_cap": None,
            "daily_token_cap": None,
            "paused": False,
            "require_human_approval": False,
            "running": 1,
            "ready": 2,
            "blocked": 1,
            "updated_at": _iso(-60),
        },
        {
            "name": "hermes",
            "target_share_pct": 20,
            "daily_card_cap": 10,
            "daily_token_cap": None,
            "paused": False,
            "require_human_approval": True,
            "running": 0,
            "ready": 1,
            "blocked": 0,
            "updated_at": _iso(-60),
        },
        {
            "name": "paused-lane",
            "target_share_pct": 0,
            "daily_card_cap": None,
            "daily_token_cap": None,
            "paused": True,
            "require_human_approval": False,
            "running": 0,
            "ready": 1,
            "blocked": 0,
            "updated_at": _iso(-60),
        },
    ]


def _sample_cards() -> list[dict[str, Any]]:
    return [
        {
            "id": "t_run_1",
            "title": "Running on worker-a1",
            "body": "Active work",
            "lane": "default",
            "tenant": "default",
            "project_id": None,
            "status": "running",
            "priority": 10,
            "created_by": "user",
            "human_approved": True,
            "assignee": "default",
            "required_capabilities": ["linux", "pool:worker"],
            "skills": ["git"],
            "model_tier": "fast",
            "model_override": None,
            "provider_override": None,
            "reasoning_effort": None,
            "workspace_kind": "scratch",
            "branch_name": "card/t_run_1",
            "max_runtime_seconds": 2700,
            "max_retries": 2,
            "consecutive_failures": 0,
            "last_error": None,
            "result": None,
            "owning_session_id": "sess_1",
            "block_kind": None,
            "blocking_question": None,
            "blocking_choices": [],
            "blocked_at": None,
            "unmet_dependencies": 0,
            "red": False,
            "current_run_id": "run_uuid_1",
            "lease_owner": "worker-a1",
            "lease_expires_at": _iso(90),
            "last_heartbeat_at": _iso(-10),
            "started_at": _iso(-120),
            "completed_at": None,
            "available_actions": ["release", "archive"],
            "metadata": {},
            "version": 2,
            "created_at": _iso(-300),
            "updated_at": _iso(-10),
        },
        {
            "id": "t_ready_pool",
            "title": "Claimable pool card",
            "body": "x" * 260,
            "lane": "default",
            "tenant": "default",
            "project_id": None,
            "status": "ready",
            "priority": 5,
            "created_by": "user",
            "human_approved": True,
            "assignee": "default",
            "required_capabilities": ["linux", "pool:worker"],
            "skills": [],
            "workspace_kind": "scratch",
            "max_runtime_seconds": 2700,
            "max_retries": 2,
            "consecutive_failures": 0,
            "owning_session_id": "sess_1",
            "unmet_dependencies": 0,
            "red": False,
            "lease_owner": None,
            "available_actions": ["release", "archive"],
            "metadata": {},
            "created_at": _iso(-200),
            "updated_at": _iso(-200),
        },
        {
            "id": "t_sched_1",
            "title": "Scheduled CI wait",
            "body": "Waiting on CI",
            "lane": "default",
            "tenant": "default",
            "status": "scheduled",
            "priority": 0,
            "created_by": "user",
            "human_approved": True,
            "assignee": "default",
            "required_capabilities": ["linux", "pool:worker"],
            "unmet_dependencies": 0,
            "red": False,
            "lease_owner": None,
            "metadata": {"wait": "ci in 5m"},
            "created_at": _iso(-150),
            "updated_at": _iso(-150),
        },
        {
            "id": "t_dep_wait",
            "title": "Ready but unmet dep",
            "body": "Blocked on parent",
            "lane": "default",
            "tenant": "default",
            "status": "ready",
            "priority": 0,
            "created_by": "user",
            "human_approved": True,
            "assignee": "default",
            "required_capabilities": ["linux"],
            "unmet_dependencies": 1,
            "red": False,
            "lease_owner": None,
            "metadata": {},
            "created_at": _iso(-140),
            "updated_at": _iso(-140),
        },
        {
            "id": "t_paused_1",
            "title": "In paused lane",
            "body": "Paused",
            "lane": "paused-lane",
            "tenant": "paused-lane",
            "status": "ready",
            "priority": 0,
            "created_by": "user",
            "human_approved": True,
            "assignee": "default",
            "required_capabilities": ["linux"],
            "unmet_dependencies": 0,
            "red": False,
            "lease_owner": None,
            "metadata": {},
            "created_at": _iso(-130),
            "updated_at": _iso(-130),
        },
        {
            "id": "t_hermes_unapproved",
            "title": "Needs human approval",
            "body": "Self-work",
            "lane": "hermes",
            "tenant": "hermes",
            "status": "ready",
            "priority": 0,
            "created_by": "agent",
            "human_approved": False,
            "assignee": "default",
            "required_capabilities": ["linux"],
            "unmet_dependencies": 0,
            "red": False,
            "lease_owner": None,
            "available_actions": ["release", "archive", "approve"],
            "metadata": {},
            "created_at": _iso(-120),
            "updated_at": _iso(-120),
        },
        {
            "id": "t_paced_1",
            "title": "LLM paced card",
            "body": "Held by pacing",
            "lane": "default",
            "tenant": "default",
            "status": "ready",
            "priority": 0,
            "created_by": "user",
            "human_approved": True,
            "assignee": "default",
            "required_capabilities": ["linux"],
            "unmet_dependencies": 0,
            "red": False,
            "lease_owner": None,
            "metadata": {"hold_reason": "llm_paced"},
            "created_at": _iso(-110),
            "updated_at": _iso(-110),
        },
        {
            "id": "t_blocked_human",
            "title": "Needs David input",
            "body": "Choose deployment target",
            "lane": "default",
            "tenant": "default",
            "status": "blocked",
            "priority": 10,
            "created_by": "user",
            "human_approved": True,
            "assignee": "default",
            "required_capabilities": [],
            "block_kind": "human",
            "blocking_question": "Ship Stage B now?",
            "blocking_choices": [{"id": "yes", "label": "Yes"}],
            "blocked_at": _iso(-50),
            "unmet_dependencies": 0,
            "red": True,
            "lease_owner": None,
            "available_actions": ["release", "archive", "retry"],
            "metadata": {},
            "created_at": _iso(-100),
            "updated_at": _iso(-50),
        },
        {
            "id": "t_done_old",
            "title": "Older done",
            "body": "ok",
            "lane": "default",
            "tenant": "default",
            "status": "done",
            "priority": 0,
            "created_by": "user",
            "human_approved": True,
            "assignee": "default",
            "started_at": _iso(-900),
            "completed_at": _iso(-800),
            "result": "done old",
            "unmet_dependencies": 0,
            "red": False,
            "metadata": {},
            "created_at": _iso(-1000),
            "updated_at": _iso(-800),
        },
        {
            "id": "t_done_new",
            "title": "Newer done",
            "body": "ok",
            "lane": "default",
            "tenant": "default",
            "status": "done",
            "priority": 0,
            "created_by": "user",
            "human_approved": True,
            "assignee": "default",
            "started_at": _iso(-400),
            "completed_at": _iso(-300),
            "result": "done new",
            "unmet_dependencies": 0,
            "red": False,
            "metadata": {},
            "created_at": _iso(-500),
            "updated_at": _iso(-300),
        },
    ]


def _sample_workers() -> list[dict[str, Any]]:
    return [
        {
            "worker_id": "hub",
            "host_type": "hub",
            "instance_id": None,
            "capabilities": ["linux", "machine:hub"],
            "max_slots": 7,
            "active_slots": 0,
            "status": "online",
            "last_seen_at": _iso(-15),
            "metadata": {
                "metrics": {
                    "cpu_load1": 1.2,
                    "cpus": 8,
                    "mem_used_pct": 42.0,
                    "disk_free_gb": 120.5,
                    "disk_total_gb": 400.0,
                    "at": _iso(-15),
                }
            },
        },
        {
            "worker_id": "worker-a1",
            "host_type": "ec2-asg",
            "instance_id": "i-0123456789abcdef0",
            "capabilities": ["linux", "git", "pytest", "pool:worker"],
            "max_slots": 16,
            "active_slots": 1,
            "status": "online",
            "last_seen_at": _iso(-5),
            "metadata": {},
        },
        {
            "worker_id": "worker-drain",
            "host_type": "ec2-asg",
            "instance_id": "i-0fedcba9876543210",
            "capabilities": ["linux", "pool:worker"],
            "max_slots": 16,
            "active_slots": 0,
            "status": "draining",
            "last_seen_at": _iso(-20),
            "metadata": {"hold_reason": "scale-in"},
        },
    ]


def test_env_helpers() -> None:
    assert ak.is_enabled({"HERMES_AURORA_KANBAN": "1"}) is True
    assert ak.is_enabled({"HERMES_AURORA_KANBAN": "true"}) is True
    assert ak.is_enabled({"HERMES_AURORA_KANBAN": "0"}) is False
    assert ak.is_enabled({}) is False

    assert ak.control_plane_url({}) == "http://127.0.0.1:8780"
    assert ak.control_plane_url({"HERMES_AURORA_CP_URL": "http://100.104.201.88:8780/"}) == "http://100.104.201.88:8780"
    assert ak.control_plane_token({"HERMES_CP_API_TOKEN": "secret-tok"}) == "secret-tok"


def test_translate_fleet_enforces_waiting_parked_held_and_hub_note() -> None:
    fleet = ak.translate_fleet(_sample_workers(), _sample_cards(), _sample_lanes(), now_ms=NOW_MS, me="hub")
    assert fleet["contract_version"] == 1
    gw = fleet["gateways"]
    assert gw["state"] == "ready"
    assert gw["source"] == "aurora"
    # Only t_ready_pool is truly claimable right now!
    assert gw["waiting"] == 1
    assert gw["parked"] == 2
    assert {p["task"]: p["wait"] for p in gw["parked_cards"]} == {
        "t_sched_1": "ci in 5m",
        "t_dep_wait": "dependency_wait",
    }
    assert gw["held"] == 3
    assert {h["task"]: h["hold_reason"] for h in gw["held_cards"]} == {
        "t_paused_1": "lane_paused",
        "t_hermes_unapproved": "awaiting_approval",
        "t_paced_1": "llm_paced",
    }

    by_name = {m["name"]: m for m in gw["machines"]}
    assert by_name["worker-a1"]["slots"] == 16
    assert by_name["worker-a1"]["waiting"] == 1
    assert by_name["worker-a1"]["ineligible"] == 0
    assert [r["task"] for r in by_name["worker-a1"]["running"]] == ["t_run_1"]

    assert by_name["hub"]["me"] is True
    assert by_name["hub"]["slots"] == 7
    assert by_name["hub"]["waiting"] == 0
    assert by_name["hub"]["ineligible"] == 1
    assert by_name["hub"]["ineligible_pool_worker"] == 1
    assert by_name["hub"]["ineligible_note"] == "pool:worker cards run on workers, not the hub"
    assert by_name["hub"]["load"]["cpu_load1"] == 1.2
    assert by_name["hub"]["load"]["stale"] is False

    assert by_name["worker-drain"]["state"] == "draining"
    assert by_name["worker-drain"]["hold_reason"] == "scale-in"


def test_aurora_client_http_roundtrip_auth_and_actions() -> None:
    seen: list[tuple[str, str, str | None, dict[str, Any] | None]] = []

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format, *args) -> None:
            pass

        def _send(self, code: int, payload: dict[str, Any]) -> None:
            body = json.dumps(payload).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self) -> None:
            seen.append(("GET", self.path, self.headers.get("Authorization"), None))
            if self.path == "/healthz":
                self._send(200, {"ok": True, "service": "hermes-control-plane"})
            elif self.path.startswith("/v1/cards"):
                self._send(200, {"cards": _sample_cards()})
            elif self.path == "/v1/lanes":
                self._send(200, {"lanes": _sample_lanes()})
            elif self.path == "/v1/workers":
                self._send(200, {"workers": _sample_workers()})
            else:
                self._send(404, {"detail": "not found"})

        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length", "0"))
            body = json.loads(self.rfile.read(length).decode("utf-8")) if length else {}
            seen.append(("POST", self.path, self.headers.get("Authorization"), body))
            if self.path == "/v1/cards/t_blocked_human/release":
                self._send(200, {"card": {"id": "t_blocked_human", "status": "ready"}})
            elif self.path == "/v1/cards/t_missing/archive":
                self._send(404, {"detail": "Card t_missing not found"})
            else:
                self._send(404, {"detail": "unknown"})

    srv = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    port = srv.server_address[1]
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    try:
        cli = ak.AuroraKanbanClient(f"http://127.0.0.1:{port}", api_token="cp-tok-123")
        assert cli.health()["ok"] is True

        fleet = ak.get_fleet(cli, profile="default", me="hub")
        assert fleet["gateways"]["waiting"] == 1

        res = ak.perform_card_action("t_blocked_human", "release", actor="david", note="go ahead", client=cli)
        assert res["card"]["status"] == "ready"

        with pytest.raises(ValueError, match="unsupported card action"):
            ak.perform_card_action("t_blocked_human", "explode", client=cli)

        with pytest.raises(ak.AuroraKanbanError) as exc_info:
            ak.perform_card_action("t_missing", "archive", client=cli)
        assert exc_info.value.status == 404

        assert all(auth == "Bearer cp-tok-123" for _, _, auth, _ in seen)
    finally:
        srv.shutdown()
        srv.server_close()


def test_aurora_tool_and_cli_secondary_verbs_dispatch() -> None:
    calls: list[tuple[str, str, dict | None]] = []

    class FakeClient(ak.AuroraKanbanClient):
        def __init__(self) -> None:
            super().__init__("http://127.0.0.1:8780", api_token="tok-local")

        def _request(self, method: str, path: str, *, query=None, body=None):  # type: ignore[override]
            calls.append((method, path, dict(body) if body else None))
            if method == "POST" and path == "/v1/cards":
                return {"created": True, "card": {"id": "t_new1", "title": body["title"], "status": body.get("status", "ready"), "lane": body.get("lane", "default")}}
            if method == "PATCH" and path.startswith("/v1/cards/"):
                return {"card": {"id": path.split("/")[-1], "title": body.get("title", "T"), "status": body.get("status", "ready"), "lane": "default"}, "unblocked_parents": []}
            if method == "POST" and path.endswith("/dependencies"):
                return {"card": {"id": path.split("/")[3], "status": "blocked"}}
            if method == "DELETE" and "/dependencies/" in path:
                return {"card": {"id": path.split("/")[3], "status": "ready"}, "removed": True}
            if method == "POST" and path.endswith("/comments"):
                return {"comment": {"id": 1, "author": body["author"], "body": body["body"]}}
            if method == "GET" and path == "/v1/lanes":
                return {"lanes": [{"name": "default", "paused": False, "require_human_approval": False, "daily_card_cap": None, "target_share_pct": 100, "running": 1, "ready": 2, "blocked": 0}]}
            if method == "GET" and path == "/v1/workers":
                return {"workers": [{"worker_id": "worker-a1", "status": "online", "max_slots": 16, "active_slots": 1}]}
            if method == "GET" and path == "/v1/cards":
                return {"cards": [{"id": "t_new1", "title": "Test", "status": "ready", "lane": "default"}]}
            if method == "GET" and path.startswith("/v1/cards/"):
                return {"card": {"id": path.split("/")[-1], "title": "Test", "status": "ready", "lane": "default"}, "runs": [], "comments": [], "dependencies": []}
            return {"ok": True, "card": {"id": "t_new1", "status": "ready"}}

    fc = FakeClient()
    env = {"HERMES_AURORA_KANBAN": "1", "HERMES_AURORA_CP_URL": "http://127.0.0.1:8780"}

    c_out = json.loads(ak.try_tool_dispatch("kanban_create", {"title": "New Aurora Card", "runs_on": ["pool:worker"]}, client=fc, env=env) or "{}")
    assert c_out["ok"] is True and c_out["source"] == "aurora" and c_out["task_id"] == "t_new1"
    assert json.loads(ak.try_tool_dispatch("kanban_comment", {"task_id": "t_new1", "body": "Progress note"}, client=fc, env=env) or "{}")["ok"] is True
    assert json.loads(ak.try_tool_dispatch("kanban_move", {"task_id": "t_new1", "status": "review"}, client=fc, env=env) or "{}")["ok"] is True
    assert json.loads(ak.try_tool_dispatch("kanban_link", {"parent_id": "t_new1", "child_id": "t_dep1"}, client=fc, env=env) or "{}")["ok"] is True
    assert ("POST", "/v1/cards/t_dep1/dependencies", {"child_id": "t_new1"}) in calls
    assert json.loads(ak.try_tool_dispatch("kanban_unlink", {"parent_id": "t_new1", "child_id": "t_dep1"}, client=fc, env=env) or "{}")["removed"] is True
    assert ("DELETE", "/v1/cards/t_dep1/dependencies/t_new1", None) in calls
    assert json.loads(ak.try_tool_dispatch("kanban_block", {"task_id": "t_new1", "reason": "Need review"}, client=fc, env=env) or "{}")["ok"] is True
    assert json.loads(ak.try_tool_dispatch("kanban_schedule", {"task_id": "t_new1", "reason": "Wait for CI"}, client=fc, env=env) or "{}")["ok"] is True
    assert json.loads(ak.try_tool_dispatch("kanban_complete", {"task_id": "t_new1", "result": "All green"}, client=fc, env=env) or "{}")["ok"] is True
    assert json.loads(ak.try_tool_dispatch("kanban_show", {"task_id": "t_new1"}, client=fc, env=env) or "{}")["source"] == "aurora"
    assert json.loads(ak.try_tool_dispatch("kanban_list", {"status": "ready"}, client=fc, env=env) or "{}")["source"] == "aurora"
    assert json.loads(ak.try_tool_dispatch("kanban_archive", {"task_id": "t_new1"}, client=fc, env=env) or "{}")["ok"] is True

    gov = ak.get_governors_config(client=fc)
    assert gov["source"] == "aurora" and gov["fleet_max_slots"] == 16 and gov["online_workers"] == 1
    assert ak.try_tool_dispatch("kanban_create", {"title": "Ignored"}, client=fc, env={"HERMES_AURORA_KANBAN": "0"}) is None


def test_session_panel_aurora_tasks_and_detail() -> None:
    class FakeClient(ak.AuroraKanbanClient):
        def __init__(self) -> None:
            super().__init__("http://127.0.0.1:8780")

        def _request(self, method: str, path: str, *, query=None, body=None):  # type: ignore[override]
            if method == "GET" and path == "/v1/cards":
                return {
                    "cards": [
                        {
                            "id": "t_sess_blk",
                            "title": "Blocked on human",
                            "status": "blocked",
                            "lane": "hermes",
                            "owning_session_id": "sess-1",
                            "block_kind": "human",
                            "blocking_question": "Ship now?",
                            "red": True,
                        },
                        {
                            "id": "t_sess_done",
                            "title": "Already finished",
                            "status": "done",
                            "lane": "default",
                            "owning_session_id": "sess-1",
                        },
                    ]
                }
            if method == "GET" and path == "/v1/cards/t_sess_blk":
                return {
                    "card": {"id": "t_sess_blk", "title": "Blocked on human", "status": "blocked", "lane": "hermes"},
                    "runs": [],
                    "comments": [{"id": 1, "author": "worker", "body": "Waiting"}],
                    "dependencies": ["t_dep_1"],
                }
            return {}

    fc = FakeClient()
    rows = ak.session_tasks_for_panel(["sess-1"], ["ready", "running", "blocked"], client=fc)
    assert [r["id"] for r in rows] == ["t_sess_blk"]
    assert rows[0]["source"] == "aurora"
    assert rows[0]["key"] == "hermes/t_sess_blk"
    assert rows[0]["red"] is True

    detail = ak.session_card_detail_for_panel("t_sess_blk", client=fc)
    assert detail is not None
    assert detail["board"] == "hermes"
    assert detail["detail"]["links"]["parents"] == ["t_dep_1"]
    assert detail["detail"]["source"] == "aurora"


def test_lanes_view_aurora_translation() -> None:
    class FakeClient(ak.AuroraKanbanClient):
        def __init__(self) -> None:
            super().__init__("http://127.0.0.1:8780")

        def _request(self, method: str, path: str, *, query=None, body=None):  # type: ignore[override]
            if path == "/v1/lanes":
                return {
                    "lanes": [
                        {"name": "babybear", "target_share_pct": 50, "daily_card_cap": None, "paused": False, "require_human_approval": False},
                        {"name": "hermes", "target_share_pct": 15, "daily_card_cap": 50, "paused": True, "require_human_approval": False},
                    ]
                }
            if path == "/v1/cards":
                return {
                    "cards": [
                        {"id": "t_1", "title": "Run", "status": "running", "lane": "babybear"},
                        {"id": "t_2", "title": "Held", "status": "ready", "lane": "hermes", "human_approved": True},
                    ]
                }
            if path == "/v1/workers":
                return {"workers": [{"worker_id": "worker-a1", "status": "online", "max_slots": 16, "active_slots": 1}]}
            return {}

    fc = FakeClient()
    view = ak.get_lanes_view(client=fc)
    assert view["configured"] is True and view["source"] == "aurora"
    assert view["lanes"]["babybear"]["running"] == 1
    assert view["lanes"]["hermes"]["held"] == 1
    assert view["totals"]["fleet_cap"] == 16
    held = ak.get_lanes_held(client=fc)
    assert [c["id"] for c in held["cards"]] == ["t_2"]


def test_lanes_attention_and_session_ask_coverage() -> None:
    """Verify Aurora lanes attention rows + session annotations satisfy Desktop plugin.js uncoveredAsks == 0."""
    class FakeClient(ak.AuroraKanbanClient):
        def __init__(self) -> None:
            super().__init__("http://127.0.0.1:8780")

        def _request(self, method: str, path: str, *, query=None, body=None):  # type: ignore[override]
            if path == "/v1/lanes":
                return {"lanes": [{"name": "default", "target_share_pct": 100, "paused": False, "require_human_approval": False}]}
            if path == "/v1/workers":
                return {"workers": [{"worker_id": "worker-a1", "status": "online", "max_slots": 16, "active_slots": 1}]}
            if path == "/v1/cards":
                return {
                    "cards": [
                        {
                            "id": "t_ask_linked",
                            "title": "Needs David approval",
                            "status": "blocked",
                            "lane": "default",
                            "block_kind": "human",
                            "blocking_question": "Approve rollout?",
                            "owning_session_id": "sess_root_1",
                            "metadata": {"board": "default"},
                        },
                        {
                            "id": "t_ask_dep",
                            "title": "Waiting on dep (not a human ask)",
                            "status": "blocked",
                            "lane": "default",
                            "block_kind": "dependency",
                            "unmet_dependencies": 1,
                            "owning_session_id": "sess_root_1",
                        },
                        {
                            "id": "t_ask_unlinked",
                            "title": "Orphan blocked card",
                            "status": "blocked",
                            "lane": "default",
                            "block_kind": "human",
                            "owning_session_id": None,
                            "metadata": {"board": "default"},
                        },
                        {
                            "id": "t_running_1",
                            "title": "Running card",
                            "status": "running",
                            "lane": "default",
                            "owning_session_id": "sess_clean",
                        },
                    ]
                }
            return {}

    fc = FakeClient()
    view = ak.get_lanes_view(client=fc, gateway="hub", profile="default")
    assert view["totals"]["blocked_on_you"] == 2
    assert view["attention"]["available"] is True
    att_by_id = {r["id"]: r for r in view["attention"]["rows"]}
    assert set(att_by_id) == {"t_ask_linked", "t_ask_unlinked"}
    assert att_by_id["t_ask_linked"]["unlinked"] is False
    assert att_by_id["t_ask_linked"]["links"] == [
        {"chat_gateway": "hub", "chat_profile": "default", "chat_session": "sess_root_1"}
    ]
    assert att_by_id["t_ask_linked"]["target"] == {"gateway": "hub", "profile": "default", "board": "default"}
    assert att_by_id["t_ask_unlinked"]["unlinked"] is True

    # Simulate compressed session whose current id differs from _lineage_root_id
    sessions = [
        {
            "id": "sess_tip_2",
            "_lineage_root_id": "sess_root_1",
            "_lineage_ids": ["sess_root_1", "sess_tip_2"],
            "profile": "default",
            "archived": False,
            "muted": False,
        },
        {
            "id": "sess_clean",
            "profile": "default",
            "archived": False,
            "muted": False,
            "needs_you": [{"kind": "card", "ref": "default/stale_card"}],
            "kanban_blocked": 1,
        },
    ]
    ak.annotate_kanban_activity_aurora(sessions, client=fc, gateway="hub", profile="default")

    s_linked, s_clean = sessions
    assert s_linked["kanban_blocked"] == 1
    assert s_linked["kanban_active"] == 1  # t_ask_dep only; human-ask t_ask_linked is in kanban_blocked
    assert s_linked["kanban_parked"] == 1  # t_ask_dep is dependency-blocked, not running
    assert s_linked["needs_you"] == [{"kind": "card", "ref": "default/t_ask_linked", "question": "Approve rollout?"}]
    st = s_linked["outcome"]["status"]
    assert st["status_version"] == 1
    assert st["kind"] == "decision"
    assert st["presentation"]["stripe"] == "stuck"
    assert st["identity"] == {
        "gateway": "hub",
        "profile": "default",
        "session_id": "sess_tip_2",
        "owner_epoch": "lineage:sess_root_1",
    }
    assert any(it["card_id"] == "t_ask_linked" and it["state"] == "open" for it in st["items"])

    # Clean session has stale needs_you/kanban_blocked cleared, running stamped
    assert "needs_you" not in s_clean
    assert "kanban_blocked" not in s_clean
    assert s_clean["kanban_running"] == 1

    # Mirror desktop-plugins/lanes/plugin.js uncoveredAsks() predicate
    def has_red_ask_coverage(sess: dict) -> bool:
        if sess.get("archived") or sess.get("offline_cached") or sess.get("muted"):
            return False
        s = (sess.get("outcome") or {}).get("status") or {}
        ident = s.get("identity") or {}
        return bool(
            s.get("status_version") == 1
            and s.get("kind") in ("done", "unresolved", "muted", "decision", "waiting", "running")
            and isinstance(s.get("revision"), int) and s["revision"] >= 0
            and isinstance(s.get("generation"), int) and s["generation"] >= 0
            and all(isinstance(ident.get(k), str) and ident[k] for k in ("gateway", "profile", "session_id", "owner_epoch"))
            and (s.get("coverage") or {}).get("state") in ("complete", "unknown")
            and isinstance((s.get("coverage") or {}).get("reasons"), list)
            and (s.get("presentation") or {}).get("stripe") == "stuck"
            and isinstance((s.get("presentation") or {}).get("reason_codes"), list)
        )

    def is_ask_owner(row: dict, sess: dict) -> bool:
        links = row.get("links") or []
        if not links:
            return True
        ident = ((sess.get("outcome") or {}).get("status") or {}).get("identity")
        if not ident:
            return False
        ids = {sess.get("id"), sess.get("_lineage_root_id"), *(sess.get("_lineage_ids") or ())}
        return any(
            lk.get("chat_session") in ids
            and lk.get("chat_gateway") == ident.get("gateway")
            and (lk.get("chat_profile") or "default") == ident.get("profile")
            for lk in links
        )

    def is_ask_ref(row: dict, sess: dict, ask: dict) -> bool:
        if ask.get("kind") != "card":
            return False
        target = row.get("target") or {}
        local = f"{target.get('board') or 'default'}/{row['id']}"
        ident = ((sess.get("outcome") or {}).get("status") or {}).get("identity") or {}
        return ask.get("ref") == local and (
            not target.get("gateway")
            or (target["gateway"] == ident.get("gateway") and (target.get("profile") or "default") == ident.get("profile"))
        )

    def outcome_has_ask(row: dict, sess: dict) -> bool:
        s = (sess.get("outcome") or {}).get("status") or {}
        ident = s.get("identity") or {}
        target = row.get("target") or {}
        return any(it.get("card_id") == row["id"] and it.get("state") == "open" for it in (s.get("items") or ())) and (
            not target.get("gateway")
            or (target["gateway"] == ident.get("gateway") and (target.get("profile") or "default") == ident.get("profile"))
        )

    uncovered = [
        r for r in view["attention"]["rows"]
        if not any(
            is_ask_owner(r, s)
            and has_red_ask_coverage(s)
            and (any(is_ask_ref(r, s, a) for a in (s.get("needs_you") or ())) or outcome_has_ask(r, s))
            for s in sessions
        )
    ]
    # Only the genuinely unlinked card remains uncovered; the linked ask has 0 uncovered gaps!
    assert [r["id"] for r in uncovered] == ["t_ask_unlinked"]


def test_session_panel_aurora_waits_deps_and_red_asks() -> None:
    """Aurora panel adapter emits structured wait, upstream/blocked_upstream, link_tasks, and valid red asks."""
    cards = {
        "t_human_1": {
            "id": "t_human_1",
            "title": "BB-1416 build",
            "status": "blocked",
            "lane": "babybear",
            "red": True,
            "block_kind": "human",
            "blocked_at": "2026-11-30T19:39:11+00:00",
            "blocking_question": "Waiting for ring custody prerequisite. Parent not landed yet.",
            "blocking_choices": [],
            "unmet_dependencies": 0,
            "owning_session_id": "sess-bb",
        },
        "t_time_1": {
            "id": "t_time_1",
            "title": "BB-1458 build",
            "status": "blocked",
            "lane": "babybear",
            "red": False,
            "block_kind": "time",
            "blocked_at": "2026-11-30T23:18:04+00:00",
            "blocking_question": "Waiting for the merge queue to land PR #1154. SCHEDULED_UNTIL=2026-12-01T11:20:00Z",
            "unmet_dependencies": 0,
            "owning_session_id": "sess-bb",
        },
        "t_pr_1": {
            "id": "t_pr_1",
            "title": "BB-212 drop-in part 4",
            "status": "scheduled",
            "lane": "babybear",
            "red": False,
            "unmet_dependencies": 0,
            "owning_session_id": "sess-bb",
            "metadata": {
                "wait": {
                    "kind": "named_probe",
                    "probe_name": "pr_state_closed",
                    "repo": "softmax-universe/babybear",
                    "pr_number": 1164,
                    "target": "softmax-universe/babybear#1164",
                },
                "wake_check": 'test "$(gh pr view 1164 --repo softmax-universe/babybear --json state --jq .state)" = CLOSED',
            },
        },
        "t_wake_card_1": {
            "id": "t_wake_card_1",
            "title": "Burn-down g-8b4508d3",
            "status": "scheduled",
            "lane": "babybear",
            "red": False,
            "unmet_dependencies": 0,
            "owning_session_id": "sess-bb",
            "metadata": {
                "wake_on_card": {"card_id": "t_01a194b9de51e620", "until_statuses": ["done"]},
                "schedule_reason": "SCHEDULED_UNTIL=2026-12-10T12:00:00Z — waiting on retention card",
            },
        },
        "t_01a194b9de51e620": {
            "id": "t_01a194b9de51e620",
            "title": "BB privacy: 3-day retention",
            "status": "scheduled",
            "lane": "babybear",
            "red": False,
            "unmet_dependencies": 0,
        },
        "t_clock_1": {
            "id": "t_clock_1",
            "title": "Retry move-babybear-domains",
            "status": "scheduled",
            "lane": "babybear",
            "red": False,
            "unmet_dependencies": 0,
            "owning_session_id": "sess-bb",
            "metadata": {
                "schedule_reason": "SCHEDULED_UNTIL=2026-12-18T02:00:00Z — Clock-only wait until 2026-12-17 18:00 PT for domain lock.",
            },
        },
        "t_todo_child": {
            "id": "t_todo_child",
            "title": "BB-1423 child",
            "status": "todo",
            "lane": "babybear",
            "red": False,
            "unmet_dependencies": 1,
            "owning_session_id": "sess-bb",
        },
        "t_stale_ready": {
            "id": "t_stale_ready",
            "title": "BB-1478 stale ready with open parent",
            "status": "ready",
            "lane": "babybear",
            "red": False,
            "unmet_dependencies": 1,
            "owning_session_id": "sess-bb",
        },
    }
    deps_by_id = {
        "t_todo_child": ["t_human_1"],
        "t_stale_ready": ["t_time_1"],
    }

    class FakeClient(ak.AuroraKanbanClient):
        def __init__(self) -> None:
            super().__init__("http://127.0.0.1:8780")

        def _request(self, method: str, path: str, *, query=None, body=None):  # type: ignore[override]
            if path == "/v1/cards":
                return {"cards": [c for c in cards.values() if c.get("owning_session_id") == "sess-bb"]}
            if path.startswith("/v1/cards/"):
                cid = path.split("/")[-1]
                if cid in cards:
                    return {"card": cards[cid], "runs": [], "comments": [], "dependencies": deps_by_id.get(cid, [])}
            return {}

    fc = FakeClient()
    rows = ak.session_tasks_for_panel(["sess-bb"], ["todo", "ready", "blocked", "scheduled"], client=fc)
    by_id = {r["id"]: r for r in rows}

    # Red human ask carries wait_state='human' and validated human_request fields (no empty choices=[])
    assert by_id["t_human_1"]["wait"]["wait_state"] == "human"
    hr = by_id["t_human_1"]["human_request"]
    assert hr["action"] and hr["why_human"] and hr["interaction"] == "reply" and hr["scope"] and hr["evidence"]
    assert "choices" not in hr

    # Non-human blocked(time) clears human_request and emits canonical clock wait with merge-queue prerequisite
    assert by_id["t_time_1"]["human_request"] is None
    assert by_id["t_time_1"]["wait"]["waiting_on"] == "the clock until 2026-12-01 11:20 UTC"
    assert by_id["t_time_1"]["wait"]["next_actor"] == "merge queue"
    assert "PR #1154" in by_id["t_time_1"]["wait"]["prerequisite"]

    # PR wake_check emits PR label + GitHub URL
    assert "PR #1164" in by_id["t_pr_1"]["wait"]["waiting_on"]
    assert by_id["t_pr_1"]["wait"]["external"]["url"] == "https://github.com/softmax-universe/babybear/pull/1164"

    # wake_on_card emits producer card target and detail hydrates it into link_tasks
    assert by_id["t_wake_card_1"]["wait"]["waiting_on"] == "producer card t_01a194b9de51e620"
    wake_detail = ak.session_card_detail_for_panel("t_wake_card_1", client=fc)
    assert wake_detail is not None
    assert wake_detail["detail"]["owner"]
    assert [lt["id"] for lt in wake_detail["detail"]["link_tasks"]] == ["t_01a194b9de51e620"]

    # Clock-only wait emits canonical clock without backstop_at
    assert by_id["t_clock_1"]["wait"]["waiting_on"] == "the clock until 2026-12-18 02:00 UTC"
    assert "backstop_at" not in by_id["t_clock_1"]["wait"]

    # Dependency-blocked todo and stale-ready carry upstream/blocked_upstream
    assert by_id["t_todo_child"]["upstream"]["id"] == "t_human_1"
    assert by_id["t_stale_ready"]["status"] == "todo"
    assert by_id["t_stale_ready"]["upstream"]["id"] == "t_time_1"
    assert by_id["t_stale_ready"]["blocked_upstream"]["id"] == "t_time_1"


def test_kanban_block_preserves_human_request_and_choices_in_aurora() -> None:
    """kanban_block must forward human_request and extract choices from human_request['choices']."""
    calls: list[tuple[str, str, dict]] = []

    class FakeClient(ak.AuroraKanbanClient):
        def __init__(self) -> None:
            super().__init__("http://127.0.0.1:8780")

        def _request(self, method: str, path: str, *, query=None, body=None):  # type: ignore[override]
            calls.append((method, path, dict(body or {})))
            return {"ok": True, "card": {"id": "t_hr_1", "status": "blocked"}}

    hr = {
        "action": "Pick how to proceed with BB CI production reuse",
        "situation": "PR #1033 landed, but train validates only changed packages.",
        "tried": "Measured releases #137-#139.",
        "why_human": "Tried: measured releases #137-#139. Only you can: choose scope.",
        "interaction": "reply",
        "scope": (
            "Situation: PR #1033 landed, but train validates only changed packages.\n"
            "Options:\n"
            "A) Close card with PR #1033 landed.\n"
            "B) Redesign CI workflow.\n"
            "C) Split out AudioBridgeHandoffTests fix first.\n"
            "Recommend: C - smallest blast radius."
        ),
        "choices": [
            {"label": "A: Close with PR #1033 landed", "value": "A"},
            {"label": "B: Redesign CI workflow", "value": "B"},
            {"label": "C: Split and fix red test first (recommended)", "value": "C"},
        ],
    }
    fc = FakeClient()
    env = {
        "HERMES_AURORA_KANBAN": "1",
        "HERMES_KANBAN_TASK": "t_hr_1",
        "HERMES_CONTROL_PLANE_RUN_ID": "run-123",
        "HERMES_CONTROL_PLANE_LEASE_TOKEN": "tok-456",
    }
    out = json.loads(
        ak.try_tool_dispatch(
            "kanban_block",
            {
                "task_id": "t_hr_1",
                "reason": "1) Read Situation and Options.\n2) Reply A, B or C.",
                "kind": "needs_input",
                "human_request": hr,
            },
            env=env,
            client=fc,
        ) or "{}"
    )
    assert out["ok"] is True
    # This legacy-shaped reply has no exact transition version: never send an unfenced deadline PATCH.
    assert len(calls) == 1
    method, path, body = calls[0]
    assert method == "POST" and path == "/v1/leases/run-123/block"
    assert body["human_request"] == hr
    assert [c["value"] for c in body["choices"]] == ["A", "B", "C"]


def test_aurora_panel_human_request_prefers_stored_metadata_brief() -> None:
    """When metadata.human_request is present, _aurora_panel_human_request must preserve it verbatim."""
    stored_hr = {
        "action": "Choose how to handle red BB releases",
        "why_human": "Tried: inspected #137-#139. Only you can: change card scope.",
        "interaction": "reply",
        "scope": "Situation: PR #1033 landed.\nOptions:\nA) Close.\nB) Expand.\nRecommend: A - fastest.",
        "evidence": "Runs 46484609847, 46516232508, 46549730882.",
        "choices": [
            {"label": "A: Close (recommended)", "value": "A"},
            {"label": "B: Expand", "value": "B"},
        ],
    }
    card = {
        "id": "t_stored_1",
        "title": "BB CI reuse",
        "status": "blocked",
        "lane": "babybear",
        "red": True,
        "block_kind": "needs_input",
        "blocking_question": "Choose how to handle red BB releases",
        "blocking_choices": stored_hr["choices"],
        "metadata": {"human_request": stored_hr},
    }
    hr = ak._aurora_panel_human_request(card)
    assert hr is not None
    assert hr["why_human"] == stored_hr["why_human"]
    assert "Situation: PR #1033 landed." in hr["scope"]
    assert [c["value"] for c in hr["choices"]] == ["A", "B"]
    translated = ak.translate_card(card)
    assert translated["human_request"]["scope"] == stored_hr["scope"]


def test_kanban_create_blocked_sends_human_request_and_choices_atomically() -> None:
    """kanban_create(initial_status='blocked', human_request=...) must send block fields in POST /v1/cards."""
    calls: list[tuple[str, str, dict]] = []

    class FakeClient(ak.AuroraKanbanClient):
        def __init__(self) -> None:
            super().__init__("http://127.0.0.1:8780")

        def _request(self, method: str, path: str, *, query=None, body=None):  # type: ignore[override]
            calls.append((method, path, dict(body or {})))
            return {
                "created": True,
                "card": {
                    "id": "t_blocked_create_1",
                    "title": (body or {}).get("title", ""),
                    "status": "blocked",
                    "block_kind": (body or {}).get("block_kind"),
                    "blocking_question": (body or {}).get("blocking_question"),
                    "blocking_choices": (body or {}).get("blocking_choices") or [],
                    "red": True,
                    "metadata": (body or {}).get("metadata") or {},
                },
            }

    hr = {
        "action": "Say ready when you and Mini 1 are set for the BB-212 drop-in video test",
        "why_human": "Tried: verified cameras and consent on both Macs. Only you can: speak the voice trigger and accept/decline on Mini 1.",
        "interaction": "reply",
        "scope": "Situation: Setup is ready.\nOptions:\nA) Ready for drop-in.\nB) Skip test.\nRecommend: A - completes BB-212.",
        "choices": [
            {"label": "A: Ready for drop-in (recommended)", "value": "ready"},
            {"label": "B: Skip test", "value": "skip"},
        ],
    }
    fc = FakeClient()
    out = json.loads(
        ak.try_tool_dispatch(
            "kanban_create",
            {
                "title": "BB-212 live drop-in AV test",
                "initial_status": "blocked",
                "human_request": hr,
                "session_id": "sess_dropin",
            },
            env={"HERMES_AURORA_KANBAN": "1"},
            client=fc,
        ) or "{}"
    )
    assert out["ok"] is True
    assert len(calls) == 1
    method, path, body = calls[0]
    assert method == "POST" and path == "/v1/cards"
    assert body["status"] == "blocked"
    assert body["block_kind"] == "needs_input"
    assert body["blocking_question"] == hr["action"]
    assert [c["value"] for c in body["blocking_choices"]] == ["ready", "skip"]
    assert body["human_request"] == hr
    assert body["metadata"]["human_request"] == hr


class _ContinueClient(ak.AuroraKanbanClient):
    """Records calls; serves one leased card (t_f340702dd43c48b8 regression)."""

    def __init__(self, *, status: str = "running", run_id: str = "run-1") -> None:
        super().__init__("http://127.0.0.1:8780", api_token="tok-local")
        self.calls: list[tuple[str, str, dict | None]] = []
        self.card = {"id": "t_cont", "title": "T", "status": status, "lane": "default", "current_run_id": run_id}

    def _request(self, method: str, path: str, *, query=None, body=None):  # type: ignore[override]
        self.calls.append((method, path, dict(body) if body else None))
        if method == "GET" and path == "/v1/cards/t_cont":
            return {"card": dict(self.card), "runs": [], "comments": [], "dependencies": []}
        if method == "POST" and path.endswith("/comments"):
            return {"comment": {"id": 7, "author": body["author"], "body": body["body"]}}
        if method == "PATCH" and path == "/v1/cards/t_cont" and set(body) == {"actor", "metadata"}:
            return {"card": dict(self.card)}  # the park's escalation-deadline stamp
        if method == "PATCH" and path == "/v1/cards/t_cont":
            if isinstance(body.get("metadata"), dict):
                self.card["metadata"] = {**(self.card.get("metadata") or {}), **body["metadata"]}
            if "status" in body:
                self.card.update(status=body["status"], current_run_id=None)
            return {"card": dict(self.card)}
        if method == "POST" and path == "/v1/cards/t_cont/waits":
            self.card.update(status="scheduled", current_run_id=None)
            self.card.setdefault("metadata", {})["scheduled_until"] = body["wake_deadline_at"]
            return {"wait": {"id": "wait-1", "kind": body["kind"], "state": "waiting"}, "card": dict(self.card)}
        if method == "POST" and path == "/v1/cards/t_cont/schedule":
            self.card.update(status="scheduled", current_run_id=None)
            return {"ok": True, "card": dict(self.card)}
        raise AssertionError(f"unexpected {method} {path}")


_CONT_ENV = {"HERMES_AURORA_KANBAN": "1", "HERMES_AURORA_CP_URL": "http://127.0.0.1:8780",
             "HERMES_CONTROL_PLANE_CARD_ID": "t_cont", "HERMES_CONTROL_PLANE_RUN_ID": "run-1",
             "HERMES_CONTROL_PLANE_LEASE_TOKEN": "lease-1"}


def test_aurora_kanban_continue_is_handled_and_requeues_now_without_completing() -> None:
    fc = _ContinueClient()
    raw = ak.try_tool_dispatch("kanban_continue", {"checkpoint": "Done: A. Next: B."}, client=fc, env=_CONT_ENV)
    assert raw is not None, "kanban_continue fell through to the legacy SQLite board"
    out = json.loads(raw)
    assert out["ok"] is True and out["source"] == "aurora" and out["status"] == "ready" and out["wake_at"] is None
    paths = [(m, p) for m, p, _ in fc.calls]
    assert ("POST", "/v1/cards/t_cont/comments") in paths
    assert not any("/leases/" in p for _, p in paths), "must not complete the lease (only next_status=done exists)"
    comment = next(b for m, p, b in fc.calls if p.endswith("/comments"))
    assert "Done: A. Next: B." in comment["body"] and "run-1" in comment["body"]
    patch = next(b for m, p, b in fc.calls if m == "PATCH")
    assert patch["status"] == "ready" and patch["metadata"]["continuation"]["run_id"] == "run-1"
    assert paths.index(("POST", "/v1/cards/t_cont/comments")) < paths.index(("PATCH", "/v1/cards/t_cont"))


def test_aurora_kanban_continue_delayed_resume_and_wake_check_schedule() -> None:
    fc = _ContinueClient()
    out = json.loads(ak.try_tool_dispatch(
        "kanban_continue",
        {"checkpoint": "Waiting on CI\nmore", "resume_after_seconds": 1200, "wake_check": "gh pr checks 1",
         "check_every": 120, "awaiting": {"kind": "ci", "ref": "softmax-universe/daveey-hermes#1"}, "metadata": {"pr": 1}},
        client=fc, env=_CONT_ENV) or "{}")
    assert out["ok"] is True and out["status"] == "scheduled" and out["wake_at"]
    patch_body = next(b for m, p, b in fc.calls if m == "PATCH" and p == "/v1/cards/t_cont")
    assert patch_body["expected_run_id"] == "run-1" and patch_body["lease_token"] == "lease-1"
    assert "status" not in patch_body
    cont = patch_body["metadata"]["continuation"]
    assert cont["resume_after_seconds"] == 1200
    assert cont["awaiting"] == {"kind": "ci", "ref": "softmax-universe/daveey-hermes#1"}
    assert cont["wait"] == {
        "kind": "ci",
        "target": "softmax-universe/daveey-hermes#1",
        "repo": "softmax-universe/daveey-hermes",
        "pr_number": 1,
    }
    assert cont["metadata"] == {"pr": 1}
    assert patch_body["metadata"]["actionability_deadline"]["policy"] == "scheduled-wake-grace-v1"
    assert patch_body["metadata"]["scheduled_until"] == out["wake_at"]
    wait_req = next(b for m, p, b in fc.calls if p == "/v1/cards/t_cont/waits")
    assert wait_req["wake_deadline_at"] == out["wake_at"] and wait_req["wake_check"] == "gh pr checks 1"
    assert wait_req["wake_every_seconds"] == 120 and wait_req["note"] == "kanban_continue: Waiting on CI"
    assert wait_req["expected_run_id"] == "run-1" and wait_req["lease_token"] == "lease-1"
    assert not any(p.endswith("/schedule") for _, p, _ in fc.calls)
    # wake_check with explicit card wait parks with the fixed 24 h clock backstop (t_98fddbcad25344d6) on /waits
    fc2 = _ContinueClient()
    json.loads(ak.try_tool_dispatch(
        "kanban_continue",
        {
            "checkpoint": "c",
            "wake_check": "hermes kanban wait-check task t_abc123 --until done",
            "wait": {"kind": "card", "target": "t_abc123", "until_statuses": ["done"]},
        },
        client=fc2, env=_CONT_ENV) or "{}")
    wait2 = next(b for m, p, b in fc2.calls if p.endswith("/waits"))
    assert wait2["wake_deadline_at"] and wait2["wake_every_seconds"] == 900
    assert wait2["kind"] == "card"
    assert wait2["target_card_id"] == "t_abc123"
    assert wait2["until_statuses"] == ["done"]


@pytest.mark.parametrize("args, fragment", [
    ({}, "checkpoint is required"),
    ({"checkpoint": "c", "resume_after_seconds": "soon"}, "integer"),
    ({"checkpoint": "c", "resume_after_seconds": 90000}, "between 0 and 86400"),
    ({"checkpoint": "c", "resume_after_seconds": 7300}, "needs wake_check"),
    ({"checkpoint": "c", "task_id": "t_other"}, "own run"),
    ({"checkpoint": "c", "check_every": "300"}, "check_every must be an integer"),
    ({"checkpoint": "c", "check_every": True}, "check_every must be an integer"),
    ({"checkpoint": "c", "resume_after_seconds": 60, "clock_only": "yes"}, "clock_only must be true or false"),
])
def test_aurora_kanban_continue_refusals_change_nothing(args: dict, fragment: str) -> None:
    fc = _ContinueClient()
    out = json.loads(ak.try_tool_dispatch("kanban_continue", args, client=fc, env=_CONT_ENV) or "{}")
    assert out["ok"] is False and fragment in out["error"]
    assert not any(m in ("PATCH", "POST") for m, _, _ in fc.calls)


def test_aurora_kanban_continue_refuses_when_run_no_longer_holds_card() -> None:
    fc = _ContinueClient(run_id="run-other")
    out = json.loads(ak.try_tool_dispatch("kanban_continue", {"checkpoint": "c"}, client=fc, env=_CONT_ENV) or "{}")
    assert out["ok"] is False and "no longer holds" in out["error"]
    assert [(m, p) for m, p, _ in fc.calls] == [("GET", "/v1/cards/t_cont")]


@pytest.mark.parametrize("status", ["done", "blocked", "archived", "running"])
def test_aurora_kanban_continue_without_run_env_never_reopens_card(status: str) -> None:
    """Review of PR #4937: with no run id the fence was skipped and a done card was PATCHed back to ready."""
    fc = _ContinueClient(status=status)
    env = {k: v for k, v in _CONT_ENV.items()
           if k not in ("HERMES_CONTROL_PLANE_RUN_ID", "HERMES_CONTROL_PLANE_LEASE_TOKEN", "HERMES_CONTROL_PLANE_CARD_ID")}
    out = json.loads(ak.try_tool_dispatch("kanban_continue", {"checkpoint": "c", "task_id": "t_cont"},
                                          client=fc, env=env) or "{}")
    assert out["ok"] is False and "no HERMES_CONTROL_PLANE_RUN_ID" in out["error"]
    assert not any(m in ("PATCH", "POST") for m, _, _ in fc.calls)
    assert fc.card["status"] == status


def test_aurora_kanban_continue_refuses_done_card_even_with_matching_run_id() -> None:
    fc = _ContinueClient(status="done")
    out = json.loads(ak.try_tool_dispatch("kanban_continue", {"checkpoint": "c"}, client=fc, env=_CONT_ENV) or "{}")
    assert out["ok"] is False and "no longer holds" in out["error"]
    assert [(m, p) for m, p, _ in fc.calls] == [("GET", "/v1/cards/t_cont")]


_COMP_RUN = "ac4fb67b-727c-43ab-89bc-fd0382a5398b"
_COMP_CARD = "t_9641037a744242e3"
_COMP_MD = {"verdict": "approve", "reviewed_sha": "d" * 40, "reviewed_pr": "https://github.com/o/r/pull/1"}


class _CompleteMetaClient:
    def __init__(self, *, fail_patch: bool = False) -> None:
        self.calls: list[tuple[Any, ...]] = []
        self.fail_patch = fail_patch
        self.card: dict[str, Any] = {"id": _COMP_CARD, "metadata": {"aurora_native": True, "keep": 1}}

    def get_card(self, cid: str) -> dict[str, Any]:
        self.calls.append(("get", cid))
        return {"card": dict(self.card)}

    def update_card(self, cid: str, body: dict[str, Any]) -> dict[str, Any]:
        self.calls.append(("patch", cid, body))
        if self.fail_patch:
            raise ak.AuroraKanbanError(503, "down")
        if "metadata" in body:
            self.card["metadata"] = body["metadata"]
        return {"card": dict(self.card)}

    def lease_complete(self, run_id: str, lease_token: str, **kwargs: Any) -> dict[str, Any]:
        return self._request(
            "POST",
            f"/v1/leases/{run_id}/complete",
            body=build_lease_complete_body(lease_token, **kwargs),
        )

    def _request(self, method: str, path: str, body: Any = None) -> dict[str, Any]:
        self.calls.append((method, path, body))
        return {"run": {"id": _COMP_RUN, "outcome": "completed"}}


def _complete_meta_env(**kw: str) -> dict[str, str]:
    base = {
        "HERMES_AURORA_KANBAN": "1",
        "HERMES_CONTROL_PLANE_CARD_ID": _COMP_CARD,
        "HERMES_CONTROL_PLANE_RUN_ID": _COMP_RUN,
        "HERMES_CONTROL_PLANE_LEASE_TOKEN": "tok",
    }
    base.update(kw)
    return base


def test_leased_completion_binds_metadata_to_the_run_before_completing() -> None:
    c = _CompleteMetaClient()
    out = json.loads(ak.try_tool_dispatch("kanban_complete", {"summary": "ok", "metadata": _COMP_MD}, client=c, env=_complete_meta_env()) or "{}")
    assert out["ok"] is True
    assert c.card["metadata"] == {
        "aurora_native": True,
        "keep": 1,
        "completion": {"run_id": _COMP_RUN, "metadata": _COMP_MD},
    }
    kinds = [x[0] for x in c.calls]
    assert kinds.index("patch") < kinds.index("POST")
    assert str(c.calls[-1][1]).endswith(f"/v1/leases/{_COMP_RUN}/complete")
    body = c.calls[-1][2]
    digest = hashlib.sha256(json.dumps(_COMP_MD, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    assert body["summary"] == f"{ak.COMPLETION_MARK}{digest} ok"
    assert body["result"] == "ok"


def test_digest_survives_the_240_char_summary_cap() -> None:
    c = _CompleteMetaClient()
    ak.try_tool_dispatch("kanban_complete", {"summary": "x" * 500, "metadata": _COMP_MD}, client=c, env=_complete_meta_env())
    body = c.calls[-1][2]
    assert len(body["summary"]) == 240
    assert body["summary"].startswith(ak.COMPLETION_MARK + ak.completion_digest(_COMP_MD))


def test_digest_is_canonical_json() -> None:
    # Pinned to the same literal as hermes-core-wt-land's test_digest_is_canonical_json.
    md = {"reviewed_sha": "a", "verdict": "approve", "notes": "\u00e9"}
    canon = '{"notes":"\u00e9","reviewed_sha":"a","verdict":"approve"}'
    assert ak.completion_digest(md) == hashlib.sha256(canon.encode()).hexdigest()


def test_unleased_completion_never_writes_or_overwrites_a_record() -> None:
    c = _CompleteMetaClient()
    bound = {"run_id": _COMP_RUN, "metadata": _COMP_MD}
    c.card["metadata"]["completion"] = bound
    out = json.loads(
        ak.try_tool_dispatch(
            "kanban_complete",
            {"task_id": _COMP_CARD, "summary": "done", "metadata": {"verdict": "x"}},
            client=c,
            env={"HERMES_AURORA_KANBAN": "1"},
        )
        or "{}"
    )
    assert c.card["metadata"]["completion"] == bound
    assert "not recorded" in out["warning"]
    assert not [x for x in c.calls if x[0] == "patch" and "metadata" in x[2]]


def test_failed_metadata_write_fails_before_completing() -> None:
    c = _CompleteMetaClient(fail_patch=True)
    out = json.loads(ak.try_tool_dispatch("kanban_complete", {"summary": "ok", "metadata": _COMP_MD}, client=c, env=_complete_meta_env()) or "{}")
    assert out["ok"] is False
    assert out["status"] == 503
    assert "POST" not in [x[0] for x in c.calls]


def test_no_metadata_is_unchanged() -> None:
    c = _CompleteMetaClient()
    ak.try_tool_dispatch("kanban_complete", {"summary": "ok"}, client=c, env=_complete_meta_env())
    assert [x[0] for x in c.calls] == ["POST"]


def test_non_object_metadata_refuses() -> None:
    c = _CompleteMetaClient()
    out = json.loads(ak.try_tool_dispatch("kanban_complete", {"metadata": "approve"}, client=c, env=_complete_meta_env()) or "{}")
    assert out["ok"] is False
    assert c.calls == []


class _OwnerClient(ak.AuroraKanbanClient):
    """Serves parent cards in the real ``GET /v1/cards/{id}`` envelope shape."""

    def __init__(self, owners: dict[str, str | None]) -> None:
        super().__init__("http://127.0.0.1:8780", api_token="tok-local")
        self.owners = owners
        self.calls: list[tuple[str, str, dict | None]] = []

    def _request(self, method: str, path: str, *, query=None, body=None):  # type: ignore[override]
        self.calls.append((method, path, dict(body) if body else None))
        if method == "GET" and path.startswith("/v1/cards/"):
            cid = path.split("/")[-1]
            return {"card": {"id": cid, "status": "running", "owning_session_id": self.owners.get(cid)},
                    "runs": [], "comments": [], "dependencies": []}
        if method == "POST" and path == "/v1/cards":
            return {"created": True, "card": {"id": "t_child", "title": body["title"], "status": "ready",
                                              "lane": "default", "owning_session_id": body.get("owning_session_id")}}
        raise AssertionError(f"unexpected {method} {path}")


def _no_session_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("HERMES_SESSION_ID", raising=False)
    monkeypatch.setattr(session_context, "get_session_env", lambda *_a, **_k: "")


def test_create_owning_session_unwraps_get_card_envelope(monkeypatch: pytest.MonkeyPatch) -> None:
    _no_session_env(monkeypatch)
    fc = _OwnerClient({"t_parent": "sess_owner"})
    assert ak._resolve_create_owning_session(None, default_tid="t_parent", src_env={}, client=fc) == "sess_owner"
    # A bare (unwrapped) card dict still works.
    class _Bare(_OwnerClient):
        def get_card(self, card_id: str) -> dict:
            return {"id": card_id, "owning_session_id": "sess_bare"}
    assert ak._resolve_create_owning_session(None, default_tid="t_p", src_env={}, client=_Bare({})) == "sess_bare"
    # Explicit session id still wins over the parent.
    assert ak._resolve_create_owning_session("sess_x", default_tid="t_parent", src_env={}, client=fc) == "sess_x"


@pytest.mark.parametrize(
    "synthetic",
    [
        "needs_you_inbox",
        "kanban_owner_needs_you",
        "kanban_owner_hermes",
        "project_inbox_hermes",
        "project_inbox_babybear",
    ],
)
def test_create_owning_session_skips_synthetic_parent_owners(monkeypatch: pytest.MonkeyPatch, synthetic: str) -> None:
    _no_session_env(monkeypatch)
    fc = _OwnerClient({"t_parent": synthetic})
    assert ak._resolve_create_owning_session(None, default_tid="t_parent", src_env={}, client=fc) is None
    # Inside a worker (`default_tid` set), ephemeral worker `HERMES_SESSION_ID` (`local-<hex>`) must NOT leak!
    monkeypatch.setattr(session_context, "get_session_env", lambda *_a, **_k: "local-worker-ctx")
    assert ak._resolve_create_owning_session(
        None, default_tid="t_parent", src_env={"HERMES_SESSION_ID": "local-worker-env"}, client=fc
    ) is None
    # Outside a worker (`default_tid` empty), `HERMES_SESSION_ID` still resolves for interactive chats.
    _no_session_env(monkeypatch)
    assert ak._resolve_create_owning_session(
        None, default_tid="", src_env={"HERMES_SESSION_ID": "sess_env"}, client=fc
    ) == "sess_env"
    # Explicit session_id still honors project_inbox_* when intentionally requested.
    assert ak._resolve_create_owning_session(
        "project_inbox_babybear", default_tid="t_parent", src_env={}, client=fc
    ) == "project_inbox_babybear"

    class _Bare(_OwnerClient):
        def get_card(self, card_id: str) -> dict:
            return {"id": card_id, "owning_session_id": synthetic}
    assert ak._resolve_create_owning_session(None, default_tid="t_p", src_env={}, client=_Bare({})) is None


def test_tool_and_cli_create_do_not_forward_parent_project_inbox_session(monkeypatch: pytest.MonkeyPatch, capsys) -> None:
    # Simulate live worker where BOTH ContextVar + HERMES_SESSION_ID hold the worker's own oneshot ID.
    monkeypatch.setattr(session_context, "get_session_env", lambda *_a, **_k: "local-worker-oneshot")
    monkeypatch.setenv("HERMES_SESSION_ID", "local-worker-oneshot")
    fc = _OwnerClient({"t_inbox_parent": "project_inbox_hermes"})
    env = {
        "HERMES_AURORA_KANBAN": "1",
        "HERMES_AURORA_CP_URL": "http://127.0.0.1:8780",
        "HERMES_CONTROL_PLANE_CARD_ID": "t_inbox_parent",
        "HERMES_SESSION_ID": "local-worker-oneshot",
    }
    out = json.loads(
        ak.try_tool_dispatch(
            "kanban_create",
            {"title": "Probe child", "lane": "babybear", "depends_on": ["t_real_parent"]},
            client=fc,
            env=env,
        )
        or "{}"
    )
    posted = [b for m, path, b in fc.calls if m == "POST" and path == "/v1/cards"]
    assert len(posted) == 1, out
    assert posted[0].get("owning_session_id") is None
    assert posted[0]["depends_on"] == ["t_real_parent"]
    assert posted[0]["lane"] == "babybear"

    fc_cli = _OwnerClient({"t_inbox_parent": "project_inbox_hermes"})
    monkeypatch.setenv("HERMES_CONTROL_PLANE_CARD_ID", "t_inbox_parent")
    monkeypatch.delenv("HERMES_KANBAN_TASK", raising=False)
    assert akd._cli_create(
        argparse.Namespace(title="Review child", body="b", board="babybear", parent=["t_real_parent"]),
        fc_cli,
        True,
    ) == 0
    capsys.readouterr()
    posted_cli = [b for m, path, b in fc_cli.calls if m == "POST" and path == "/v1/cards"]
    assert len(posted_cli) == 1
    assert posted_cli[0].get("owning_session_id") is None
    assert posted_cli[0]["depends_on"] == ["t_real_parent"]
    assert posted_cli[0]["lane"] == "babybear"


def test_tool_create_prefers_control_plane_card_over_kanban_task(monkeypatch: pytest.MonkeyPatch) -> None:
    _no_session_env(monkeypatch)
    fc = _OwnerClient({"t_cp": "sess_cp", "t_legacy": "sess_legacy"})
    env = {"HERMES_AURORA_KANBAN": "1", "HERMES_AURORA_CP_URL": "http://127.0.0.1:8780",
           "HERMES_CONTROL_PLANE_CARD_ID": "t_cp", "HERMES_KANBAN_TASK": "t_legacy"}
    out = json.loads(ak.try_tool_dispatch("kanban_create", {"title": "Child"}, client=fc, env=env) or "{}")
    assert ("GET", "/v1/cards/t_cp", None) in fc.calls
    assert not any(path == "/v1/cards/t_legacy" for _m, path, _b in fc.calls)
    posted = [b for m, path, b in fc.calls if m == "POST" and path == "/v1/cards"]
    assert posted and posted[0]["owning_session_id"] == "sess_cp", out


def test_cli_create_prefers_control_plane_card_over_kanban_task(monkeypatch: pytest.MonkeyPatch, capsys) -> None:
    import argparse
    from hermes_cli import aurora_kanban_dispatch as akd
    _no_session_env(monkeypatch)
    monkeypatch.setenv("HERMES_CONTROL_PLANE_CARD_ID", "t_cp")
    monkeypatch.setenv("HERMES_KANBAN_TASK", "t_legacy")
    fc = _OwnerClient({"t_cp": "sess_cp", "t_legacy": "sess_legacy"})
    assert akd._cli_create(argparse.Namespace(title="Child", body="b"), fc, True) == 0
    posted = [b for m, path, b in fc.calls if m == "POST" and path == "/v1/cards"]
    assert posted and posted[0]["owning_session_id"] == "sess_cp"
    assert not any(path == "/v1/cards/t_legacy" for _m, path, _b in fc.calls)


def test_pytest_guard_blocks_live_aurora_env_and_prod_port(monkeypatch, tmp_path) -> None:
    from pathlib import Path as _Path

    monkeypatch.setenv("PYTEST_CURRENT_TEST", "tests/test_aurora_kanban.py::test_pytest_guard")
    monkeypatch.delenv("HERMES_AURORA_ALLOW_IN_PYTEST", raising=False)
    monkeypatch.delenv("HERMES_HOME", raising=False)
    monkeypatch.delenv("HERMES_AURORA_KANBAN", raising=False)
    monkeypatch.delenv("HERMES_AURORA_PRIMARY", raising=False)

    # Never fall back to ~/.hermes/aurora-cp.env inside pytest (unset, "~/.hermes", or explicit ~/.hermes)
    assert ak._load_aurora_env_file() == {}
    monkeypatch.setenv("HERMES_HOME", "~/.hermes")
    assert ak._load_aurora_env_file() == {}
    monkeypatch.setenv("HERMES_HOME", str(_Path.home() / ".hermes"))
    assert ak._load_aurora_env_file() == {}

    # Guard also recognizes PYTEST_VERSION and HERMES_TEST_ISOLATION markers
    assert ak._pytest_live_aurora_blocked({"PYTEST_VERSION": "8.0"}) is True
    assert ak._pytest_live_aurora_blocked({"HERMES_TEST_ISOLATION": "1"}) is True
    assert ak._pytest_live_aurora_blocked({}) is False

    # Temp HERMES_HOME with its own test aurora-cp.env IS allowed
    (tmp_path / "aurora-cp.env").write_text("HERMES_CP_API_TOKEN=test-isolated\n", encoding="utf-8")
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    assert ak._load_aurora_env_file() == {"HERMES_CP_API_TOKEN": "test-isolated"}

    # Refuses live HTTP requests targeting port 8780, port-less localhost, non-loopback, or malformed ports
    for bad_url in (
        "http://127.0.0.1:8780",
        "http://localhost",
        "http://[::1]:8780",
        "http://100.104.201.88:8780",
        "http://127.0.0.1:notaport",
        "http://127.0.0.1:99999",
    ):
        assert ak._is_live_control_plane_url(bad_url) is True
        cli = ak.AuroraKanbanClient(bad_url, api_token="tok")
        with pytest.raises(ak.AuroraKanbanError, match="Refusing live Aurora Control Plane call"):
            cli.list_lanes()

    # Ephemeral loopback ports are allowed for local test servers
    assert ak._is_live_control_plane_url("http://127.0.0.1:18780") is False
    assert ak._is_live_control_plane_url("http://[::1]:18780") is False

    # Opt-in override disables the pytest guard
    monkeypatch.setenv("HERMES_AURORA_ALLOW_IN_PYTEST", "1")
    assert ak._pytest_live_aurora_blocked() is False


def test_lanes_view_held_and_card_detail_surface_daily_cap_holds() -> None:
    calls: list[tuple[str, str, Any]] = []

    class FakeClient(ak.AuroraKanbanClient):
        def __init__(self) -> None:
            super().__init__("http://127.0.0.1:8780")

        def _request(self, method: str, path: str, *, query=None, body=None):  # type: ignore[override]
            calls.append((method, path, body))
            if path == "/v1/lanes":
                return {
                    "lanes": [
                        {
                            "name": "babybear",
                            "target_share_pct": 50,
                            "daily_card_cap": 17,
                            "distinct_cards_today": 74,
                            "capped": True,
                            "cap_resets_at": "2026-12-02T00:00:00+00:00",
                            "paused": False,
                            "require_human_approval": False,
                        },
                        {
                            "name": "hermes",
                            "target_share_pct": 15,
                            "daily_card_cap": 50,
                            "daily_cards_used": 50,
                            "paused": False,
                            "require_human_approval": False,
                        },
                    ]
                }
            if path == "/v1/cards":
                return {
                    "cards": [
                        {
                            "id": "t_cap_1",
                            "title": "Capped ready card",
                            "status": "ready",
                            "lane": "babybear",
                            "human_approved": True,
                            "unmet_dependencies": 0,
                            "queue_reason": "lane babybear hit daily card cap (74/17, resets 00:00Z)",
                        },
                        {
                            "id": "t_cap_2",
                            "title": "Hermes daily_cards_used cap",
                            "status": "ready",
                            "lane": "hermes",
                            "human_approved": True,
                            "unmet_dependencies": 0,
                        },
                        {
                            "id": "t_dep_1",
                            "title": "Waiting on dep",
                            "status": "ready",
                            "lane": "babybear",
                            "human_approved": True,
                            "unmet_dependencies": 1,
                        },
                    ]
                }
            if path == "/v1/cards/t_cap_1":
                return {
                    "card": {
                        "id": "t_cap_1",
                        "title": "Capped ready card",
                        "status": "ready",
                        "lane": "babybear",
                        "queue_reason": "lane babybear hit daily card cap (74/17, resets 00:00Z)",
                    },
                    "runs": [],
                    "comments": [],
                    "dependencies": [],
                }
            if path == "/v1/cards/t_cap_2":
                return {
                    "card": {
                        "id": "t_cap_2",
                        "title": "Hermes daily_cards_used cap",
                        "status": "ready",
                        "lane": "hermes",
                        "admission_hold": {"summary": "lane hermes hit daily cap (50/50)"},
                    },
                    "runs": [],
                    "comments": [],
                    "dependencies": [],
                }
            if path == "/v1/workers":
                return {"workers": [{"worker_id": "worker-a3", "status": "online", "max_slots": 16, "active_slots": 2}]}
            if method == "PUT" and path == "/v1/lanes/nope":
                raise ak.AuroraKanbanError(404, "HTTP 404 PUT /v1/lanes/nope", detail={"detail": "unknown lane: nope"})
            return {}

    fc = FakeClient()
    view = ak.get_lanes_view(client=fc)
    assert view["lanes"]["babybear"]["capped"] is True
    assert view["lanes"]["babybear"]["held"] == 1
    assert view["lanes"]["babybear"]["ready"] == 0
    assert view["lanes"]["babybear"]["admitted_today"] == 74
    # Fallback to daily_cards_used without explicit capped flag
    assert view["lanes"]["hermes"]["capped"] is True
    assert view["lanes"]["hermes"]["held"] == 1
    assert view["lanes"]["hermes"]["admitted_today"] == 50
    assert view["totals"]["held"] == 2
    assert view["governors"]["state"] == "held"
    assert {g["lane"]: g["kind"] for g in view["gates"]} == {"babybear": "lane_cap", "hermes": "lane_cap"}

    held = ak.get_lanes_held(client=fc)
    held_by_id = {c["id"]: c for c in held["cards"]}
    assert set(held_by_id) == {"t_cap_1", "t_cap_2"}
    assert "74/17" in held_by_id["t_cap_1"]["reason"]
    assert "50/50" in held_by_id["t_cap_2"]["reason"]

    detail = ak.get_card_detail("t_cap_1", client=fc)
    assert detail["task"]["queue_reason"] == "lane babybear hit daily card cap (74/17, resets 00:00Z)"
    assert detail["queue_note"] == "lane babybear hit daily card cap (74/17, resets 00:00Z)"

    # Panel detail mirrors queue_note and supports admission_hold.summary fallback
    from hermes_cli import aurora_kanban_panel as akp

    panel_detail = akp.session_card_detail_for_panel("t_cap_2", client=fc)
    assert panel_detail["detail"]["queue_note"] == "lane hermes hit daily cap (50/50)"

    # update_lane_from_plugin sends actor="lanes-plugin" and maps 404 -> ValueError
    ak.update_lane_from_plugin("babybear", {"share": 55}, client=fc)
    put_call = [c for c in calls if c[0] == "PUT" and c[1] == "/v1/lanes/babybear"][-1]
    assert put_call[2]["actor"] == "lanes-plugin"
    assert put_call[2]["target_share_pct"] == 55

    with pytest.raises(ValueError, match="unknown lane: nope"):
        ak.update_lane_from_plugin("nope", {"share": 1}, client=fc)


# --- lease fencing + schedule payload regressions (PR #4944 review items 2, 3) ---------------------


def _recording_client(*, lease_status: int | None = 0, lease_fail: bool = False) -> tuple[Any, list[tuple[str, str, dict]]]:
    """Fake control plane recording every request; lease endpoints raise when ``lease_fail``."""
    calls: list[tuple[str, str, dict]] = []

    class FakeClient(ak.AuroraKanbanClient):
        def __init__(self) -> None:
            super().__init__("http://127.0.0.1:8780")

        def _request(self, method: str, path: str, *, query=None, body=None):  # type: ignore[override]
            payload = dict(body or {})
            calls.append((method, path, payload))
            is_fenced_card_write = path.endswith(("/waits", "/holds", "/schedule")) and (
                "expected_run_id" in payload or "lease_token" in payload
            )
            if (path.startswith("/v1/leases/") or is_fenced_card_write) and lease_fail:
                raise ak.AuroraKanbanError(lease_status, "stale lease")
            if method == "PATCH":
                return {"card": {"id": path.rsplit("/", 1)[-1], "status": payload.get("status", "ready")}}
            return {"ok": True, "card": {"id": "t_lease_1", "status": "done"}}

    return FakeClient(), calls


_LEASE_ENV = {
    "HERMES_AURORA_KANBAN": "1",
    "HERMES_KANBAN_TASK": "t_lease_1",
    "HERMES_CONTROL_PLANE_RUN_ID": "run/1 x",
    "HERMES_CONTROL_PLANE_LEASE_TOKEN": "tok-1",
}


@pytest.mark.parametrize("status", [409, 403, 404, 500, None])
@pytest.mark.parametrize(
    ("tool", "args", "expected_paths"),
    [
        ("kanban_complete", {"result": "done"}, ["/v1/leases/run%2F1%20x/complete"]),
        ("kanban_block", {"reason": "transient upstream 503", "kind": "transient"}, ["/v1/leases/run%2F1%20x/block"]),
        (
            "kanban_wait",
            {"wait": {"kind": "clock"}, "deadline_at": "2026-12-03T12:00:00Z"},
            ["/v1/cards/t_lease_1/waits"],
        ),
        (
            "kanban_schedule",
            {"reason": "soak SCHEDULED_UNTIL=2026-12-03T12:00:00Z"},
            ["/v1/cards/t_lease_1/waits"],
        ),
    ],
)
def test_lost_lease_never_falls_back_to_unfenced_patch(
    tool: str, args: dict, expected_paths: list[str], status: int | None
) -> None:
    fc, calls = _recording_client(lease_status=status, lease_fail=True)
    out = json.loads(ak.try_tool_dispatch(tool, {"task_id": "t_lease_1", **args}, client=fc, env=_LEASE_ENV) or "{}")
    assert out["ok"] is False and out["source"] == "aurora"
    assert out["status"] == status
    assert [(m, p) for m, p, _ in calls] == [("POST", expected_paths[0])]
    for _m, path, payload in calls:
        assert path != "/v1/cards/t_lease_1"
        if path.endswith(("/waits", "/schedule")):
            assert payload["expected_run_id"] == "run/1 x"
            assert payload["lease_token"] == "tok-1"


@pytest.mark.parametrize("tool", ["kanban_complete", "kanban_block"])
def test_no_lease_env_still_patches_card(tool: str) -> None:
    fc, calls = _recording_client()
    env = {"HERMES_AURORA_KANBAN": "1"}
    out = json.loads(ak.try_tool_dispatch(tool, {"task_id": "t_lease_1", "result": "x", "reason": "y"}, client=fc, env=env) or "{}")
    assert out["ok"] is True
    assert [(m, p) for m, p, _ in calls] == [("PATCH", "/v1/cards/t_lease_1")]


def test_tool_schedule_forwards_awaiting_check_every_and_wake_check() -> None:
    fc, calls = _recording_client()
    out = json.loads(
        ak.try_tool_dispatch(
            "kanban_schedule",
            {
                "task_id": "t_park_1",
                "reason": "Waiting on CI",
                "awaiting": "ci:run-42",
                "awaiting_why": "required checks pending",
                "wake_check": "gh run view 42 --exit-status",
                "check_every": 600,
                "clock_only": False,
                "watch": True,
            },
            client=fc,
            env={"HERMES_AURORA_KANBAN": "1"},
        )
        or "{}"
    )
    assert out["ok"] is True
    sched_call = next(c for c in calls if c[0] == "POST" and c[1].endswith("/schedule"))
    assert sched_call[1] == "/v1/cards/t_park_1/schedule"
    assert sched_call[2]["metadata"]["watch"] is True
    assert sched_call[2]["metadata"]["clock_only"] is False
    assert sched_call[2]["metadata"]["awaiting"] == {"kind": "ci", "ref": "run-42", "why": "required checks pending"}
    assert sched_call[2]["metadata"]["awaiting_why"] == "required checks pending"
    wait_payload = sched_call[2]["wait"]
    assert wait_payload["kind"] == "ci"
    assert wait_payload["target"] == "run-42"
    assert wait_payload["wake_check"] == "gh run view 42 --exit-status"
    assert wait_payload["wake_every_seconds"] == 600
    pred = wait_payload["predicate"]
    assert pred["watch"] is True
    assert pred["awaiting"] == {"kind": "ci", "ref": "run-42", "why": "required checks pending"}
    assert pred["awaiting_why"] == "required checks pending"
    assert pred["check_every_seconds"] == 600


def test_tool_schedule_accepts_awaiting_dict_and_rejects_invalid() -> None:
    fc, calls = _recording_client()
    env = {"HERMES_AURORA_KANBAN": "1"}
    ok = json.loads(ak.try_tool_dispatch(
        "kanban_schedule",
        {"task_id": "t_park_1", "reason": "r", "awaiting": {"kind": "card", "ref": "t_dep1"}}, client=fc, env=env) or "{}")
    assert ok["ok"] is True
    sched_call = next(c for c in calls if c[0] == "POST" and c[1].endswith("/schedule"))
    wait_payload = sched_call[2]["wait"]
    assert wait_payload["kind"] == "card"
    assert wait_payload["target_card_id"] == "t_dep1"
    assert wait_payload["predicate"]["awaiting"] == {"kind": "card", "ref": "t_dep1"}
    assert sched_call[2]["metadata"]["watch"] is False
    calls.clear()
    bad = json.loads(ak.try_tool_dispatch(
        "kanban_schedule", {"task_id": "t_park_1", "awaiting": "bogus:x"}, client=fc, env=env) or "{}")
    assert bad["ok"] is False and not calls  # a malformed producer never becomes a bare scheduled card


def test_cli_schedule_forwards_awaiting_awaiting_why_and_check_every(monkeypatch: pytest.MonkeyPatch) -> None:
    from argparse import Namespace

    from hermes_cli import aurora_kanban_dispatch as disp

    monkeypatch.setenv("HERMES_AURORA_KANBAN", "1")
    fc, calls = _recording_client()
    args = Namespace(
        task_id="t_park_2", reason=["Waiting", "on", "vendor"], wake_check="true", check_every=1800,
        awaiting="external:vendor/ticket-9", awaiting_why="vendor reply due", clock_only=False, json=True,
    )
    assert disp.try_cli_dispatch("schedule", args, client=fc) == 0
    patch = next(c for c in calls if c[0] == "PATCH")
    meta = patch[2]["metadata"]
    assert meta["awaiting"] == {"kind": "external", "ref": "vendor/ticket-9", "why": "vendor reply due"}
    assert meta["awaiting_why"] == "vendor reply due"
    assert meta["check_every"] == 1800
    assert meta["wake_check"] == "true"
    calls.clear()  # a clock park keeps --clock-only too
    args = Namespace(task_id="t_park_2", reason="soak", awaiting="clock:", awaiting_why="soak window", clock_only=True, json=True)
    assert disp.try_cli_dispatch("schedule", args, client=fc) == 0
    assert next(c for c in calls if c[0] == "PATCH")[2]["metadata"]["clock_only"] is True


def test_cli_schedule_invalid_awaiting_exits_nonzero_without_writing(monkeypatch: pytest.MonkeyPatch) -> None:
    from argparse import Namespace

    from hermes_cli import aurora_kanban_dispatch as disp

    monkeypatch.setenv("HERMES_AURORA_KANBAN", "1")
    fc, calls = _recording_client()
    args = Namespace(task_id="t_park_2", reason="x", awaiting="bogus:x", json=True)
    assert disp.try_cli_dispatch("schedule", args, client=fc) != 0
    assert not calls


def test_tool_create_origin_intent_returns_terminal_rejection_without_writing(monkeypatch: pytest.MonkeyPatch) -> None:
    from hermes_cli import aurora_kanban_dispatch as disp

    monkeypatch.setenv("HERMES_AURORA_KANBAN", "1")
    fc, calls = _recording_client()
    raw = disp.try_tool_dispatch(
        "kanban_create",
        {"title": "Duplicate helper", "body": "x", "board": "default"},
        client=fc,
        origin_intent={"request_id": "sw-test-origin-1", "origin": {"gateway": "macbook"}},
    )
    assert raw is not None
    assert not calls  # zero POST /v1/cards writes
    res = json.loads(raw)
    assert res["ok"] is False
    assert res["created"] is False
    assert res["status"] == "rejected"
    assert res["code"] == "origin_aurora_primary_retired"
    assert res["handoff_complete"] is False


def test_tool_create_bare_selfwork_intent_is_idempotent_and_completes_handoff(monkeypatch: pytest.MonkeyPatch) -> None:
    from hermes_cli import aurora_kanban_dispatch as disp

    monkeypatch.setenv("HERMES_AURORA_KANBAN", "1")
    fc, calls = _recording_client()
    raw = disp.try_tool_dispatch(
        "kanban_create",
        {"title": "Bare selfwork card", "body": "body", "board": "default"},
        client=fc,
        selfwork_intent={"request_id": "sw-bare-123", "sender": "gw:macbook"},
    )
    assert raw is not None
    post = next(c for c in calls if c[0] == "POST" and c[1] == "/v1/cards")
    assert post[2]["idempotency_key"] == "sw-bare-123"
    assert post[2]["created_by"] == "gw:macbook"
    res = json.loads(raw)
    assert res["ok"] is True
    assert res["created"] is True
    assert res["disposition"] == "create"
    assert res["ownership_pending"] is False
    assert res["code"] == "self_work_accepted"
    assert res["handoff_complete"] is True
    assert res["request_id"] == "sw-bare-123"
    assert res["task_id"]

    # Also verify idempotent replay (Aurora returns created=False) still preserves self-work acceptance fields
    fc_replay, _ = _recording_client()
    orig_req = fc_replay._request

    def _replay_req(method: str, path: str, body=None, **kwargs):
        out = orig_req(method, path, body=body, **kwargs)
        if method == "POST" and path == "/v1/cards":
            out = {**out, "created": False}
        return out

    fc_replay._request = _replay_req  # type: ignore[method-assign]
    raw_replay = disp.try_tool_dispatch(
        "kanban_create",
        {"title": "Bare selfwork card", "body": "body", "board": "default"},
        client=fc_replay,
        selfwork_intent={"request_id": "sw-bare-123", "sender": "gw:macbook"},
    )
    assert raw_replay is not None
    replay_res = json.loads(raw_replay)
    assert replay_res["created"] is True
    assert replay_res["disposition"] == "create"
    assert replay_res["ownership_pending"] is False
    assert replay_res["code"] == "self_work_accepted"
    assert replay_res["handoff_complete"] is True
    assert replay_res["task_id"]


def test_lanes_view_held_and_update_support_max_workers() -> None:
    calls: list[tuple[str, str, Any]] = []
    lane_state: dict[str, Any] = {
        "name": "babybear",
        "target_share_pct": 50,
        "daily_card_cap": None,
        "daily_cards_used": 0,
        "capped": False,
        "max_concurrent_runs": 4,
        "concurrency_capped": True,
        "max_concurrent_runs_set_by": "repo-manager:babybear",
        "max_concurrent_runs_reason": "CI red",
        "max_concurrent_runs_expires_at": "2026-12-03T19:00:00+00:00",
        "paused": False,
        "require_human_approval": False,
    }

    class FakeClient(ak.AuroraKanbanClient):
        def __init__(self) -> None:
            super().__init__("http://127.0.0.1:8780")

        def _request(self, method: str, path: str, *, query=None, body=None):  # type: ignore[override]
            calls.append((method, path, dict(body) if isinstance(body, dict) else body))
            if method == "GET" and path == "/v1/lanes":
                return {"lanes": [dict(lane_state)]}
            if method == "PUT" and path == "/v1/lanes/babybear":
                if (body or {}).get("clear_max_concurrent_runs"):
                    lane_state["max_concurrent_runs"] = None
                    lane_state["concurrency_capped"] = False
                    lane_state["max_concurrent_runs_set_by"] = None
                    lane_state["max_concurrent_runs_reason"] = None
                    lane_state["max_concurrent_runs_expires_at"] = None
                elif "max_concurrent_runs" in (body or {}):
                    lane_state["max_concurrent_runs"] = int(body["max_concurrent_runs"])
                    lane_state["concurrency_capped"] = True
                return {"lane": dict(lane_state)}
            if method == "GET" and path == "/v1/cards":
                return {
                    "cards": [
                        {
                            "id": "t_mw_1",
                            "title": "Held by concurrency cap",
                            "status": "ready",
                            "lane": "babybear",
                            "human_approved": True,
                            "unmet_dependencies": 0,
                        }
                    ]
                }
            if method == "GET" and path == "/v1/workers":
                return {"workers": [{"worker_id": "w1", "status": "online", "max_slots": 16, "active_slots": 4}]}
            return {}

    fc = FakeClient()
    view = ak.get_lanes_view(client=fc)
    bb = view["lanes"]["babybear"]
    assert bb["limits"] == {"max_workers": 4}
    assert bb["max_workers"] == 4
    assert bb["concurrency_capped"] is True
    assert bb["held"] == 1
    assert bb["strip"]["cap"] == 4 and bb["strip"]["cap_kind"] == "max"
    assert any(
        h["id"] == "lane_max_workers" and h["group"] == "lane_dial" and "max 4w" in h["name"]
        for h in bb["holds"]
    )

    held = ak.get_lanes_held("babybear", client=fc)
    assert [c["id"] for c in held["cards"]] == ["t_mw_1"]
    assert "max 4w" in (held["cards"][0].get("reason") or "")

    after_clear = ak.update_lane_from_plugin("babybear", {"max_workers": None}, client=fc)
    put_calls = [b for m, p, b in calls if m == "PUT" and p == "/v1/lanes/babybear"]
    assert put_calls == [{"clear_max_concurrent_runs": True, "actor": "lanes-plugin"}]
    assert after_clear["lanes"]["babybear"]["limits"] == {"max_workers": None}
    assert after_clear["lanes"]["babybear"]["concurrency_capped"] is False

    after_set = ak.update_lane_from_plugin("babybear", {"max_workers": 6}, client=fc)
    put_calls = [b for m, p, b in calls if m == "PUT" and p == "/v1/lanes/babybear"]
    assert put_calls[-1] == {"max_concurrent_runs": 6, "actor": "lanes-plugin"}
    assert after_set["lanes"]["babybear"]["limits"] == {"max_workers": 6}
