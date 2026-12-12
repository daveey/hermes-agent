"""Aurora control-plane dispatch for ``tools.kanban_tools`` (Phase-3 cutover 1/3).

Verifies worker env aliases, Aurora REST dispatch for every registered kanban tool,
run-ownership fencing on ``kanban_continue`` / ``kanban_complete`` / ``kanban_block``,
choice-label clamping, dependency direction, and zero local SQLite ``kanban.db`` access.
"""

from __future__ import annotations

import base64
import hashlib
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

import pytest

from hermes_cli import control_plane, kanban_db, kanban_db_connect


class _FakeAurora:
    def __init__(self) -> None:
        self.run_id = "11111111-1111-4111-8111-111111111111"
        self.lease_token = "22222222-2222-4222-8222-222222222222"
        self.cards: dict[str, dict] = {
            "t_aaa": {
                "id": "t_aaa",
                "title": "Running card",
                "status": "running",
                "priority": 10,
                "lane": "hermes",
                "current_run_id": self.run_id,
                "metadata": {},
            },
            "t_bbb": {
                "id": "t_bbb",
                "title": "Blocked card",
                "status": "blocked",
                "priority": 5,
                "lane": "default",
                "current_run_id": None,
                "metadata": {},
            },
        }
        self.comments: list[tuple[str, dict]] = []
        self.dependencies: list[tuple[str, str]] = []
        self.attachments: dict[str, list[dict]] = {"t_aaa": []}
        self.requests: list[tuple[str, str, dict, dict]] = []
        self.fail_lease_complete_409 = False
        self.url = ""


@pytest.fixture
def aurora_server():
    state = _FakeAurora()

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format, *args):
            pass

        def _send(self, code: int, body: dict):
            raw = json.dumps(body).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def _read_json(self) -> dict:
            length = int(self.headers.get("Content-Length") or 0)
            if not length:
                return {}
            return json.loads(self.rfile.read(length).decode("utf-8"))

        def _record(self, body=None):
            u = urlparse(self.path)
            state.requests.append((
                self.command,
                u.path,
                {k: v[0] for k, v in parse_qs(u.query).items()},
                {
                    "auth": self.headers.get("Authorization"),
                    "worker_card_id": self.headers.get("X-Hermes-Worker-Card-Id"),
                    "worker_role": self.headers.get("X-Hermes-Worker-Role"),
                    "body": body,
                },
            ))
            return u

        def do_GET(self):
            u = self._record()
            parts = u.path.strip("/").split("/")
            if u.path == "/v1/cards":
                q = parse_qs(u.query)
                cards = list(state.cards.values())
                if "status" in q:
                    cards = [c for c in cards if c["status"] == q["status"][0]]
                return self._send(200, {"cards": cards})
            if len(parts) == 3 and parts[:2] == ["v1", "cards"]:
                card = state.cards.get(parts[2])
                if not card:
                    return self._send(404, {"detail": "not found"})
                return self._send(200, {
                    "card": card,
                    "dependencies": [pre for wait, pre in state.dependencies if wait == parts[2]],
                    "runs": getattr(state, "runs", []),
                    "comments": [c for cid, c in state.comments if cid == parts[2]],
                    "events": [],
                })
            if len(parts) == 4 and parts[:2] == ["v1", "cards"] and parts[3] == "attachments":
                return self._send(200, {"card_id": parts[2], "attachments": state.attachments.get(parts[2], [])})
            self._send(404, {"detail": f"unknown GET {u.path}"})

        def do_PATCH(self):
            body = self._read_json()
            u = self._record(body)
            parts = u.path.strip("/").split("/")
            if len(parts) == 3 and parts[:2] == ["v1", "cards"] and parts[2] in state.cards:
                card = state.cards[parts[2]]
                for k in ("status", "result", "block_kind", "blocking_question", "blocking_choices", "assignee"):
                    if k in body:
                        card[k] = body[k]
                if isinstance(body.get("metadata"), dict):
                    card["metadata"] = {**(card.get("metadata") or {}), **body["metadata"]}
                if body.get("status") and body["status"] != "running":
                    card["current_run_id"] = None
                return self._send(200, {"card": card})
            self._send(404, {"detail": f"unknown PATCH {u.path}"})

        def do_POST(self):
            body = self._read_json()
            u = self._record(body)
            parts = u.path.strip("/").split("/")
            if u.path == "/v1/cards":
                cid = f"t_new{len(state.cards)}"
                card = {"id": cid, "status": body.get("status", "ready"), **body}
                state.cards[cid] = card
                return self._send(201, {"card": card})
            if len(parts) == 4 and parts[:2] == ["v1", "cards"] and parts[2] in state.cards:
                cid, action = parts[2], parts[3]
                if action == "comments":
                    state.comments.append((cid, body))
                    return self._send(201, {"comment": {"id": len(state.comments), **body}})
                if action == "schedule":
                    card = state.cards[cid]
                    card["status"] = "scheduled"
                    card["current_run_id"] = None
                    card["metadata"] = {**(card.get("metadata") or {}), **(body.get("metadata") or {})}
                    return self._send(200, {"ok": True, "card": card})
                if action == "dependencies":
                    state.dependencies.append((cid, body["child_id"]))
                    return self._send(200, {"card": state.cards[cid], "added": True})
                if action == "attachments":
                    entry = {"id": len(state.attachments.get(cid, [])) + 1, "filename": body["filename"], "sha256": body["sha256"]}
                    state.attachments.setdefault(cid, []).append(entry)
                    return self._send(201, {"attachment": entry})
                if action == "holds":
                    card = state.cards[cid]
                    card["status"] = "blocked"
                    card["red"] = True
                    card["block_kind"] = "needs_input"
                    card["blocking_question"] = body["question"]
                    card["blocking_choices"] = body.get("choices") or []
                    card["current_run_id"] = None
                    return self._send(200, {"hold": {"id": "hold-1", "kind": body["kind"], "state": "active"}, "card": card})
                if action == "waits":
                    card = state.cards[cid]
                    card["status"] = "scheduled"
                    card["current_run_id"] = None
                    card["metadata"] = {**(card.get("metadata") or {}), "scheduled_until": body["wake_deadline_at"]}
                    return self._send(200, {"wait": {"id": "wait-1", "kind": body["kind"], "state": "waiting"}, "card": card})
                if action == "unblock":
                    state.cards[cid]["status"] = "ready"
                    return self._send(200, {"card": state.cards[cid]})
            if len(parts) == 4 and parts[:2] == ["v1", "leases"]:
                run_id, action = parts[2], parts[3]
                if action == "complete":
                    if state.fail_lease_complete_409:
                        return self._send(409, {"detail": {"code": "stale_lease_token", "message": "stale"}})
                    state.cards["t_aaa"]["status"] = body.get("next_status", "done")
                    state.cards["t_aaa"]["current_run_id"] = None
                    return self._send(200, {"ok": True, "run_id": run_id, "status": "done"})
                if action == "block":
                    state.cards["t_aaa"]["status"] = "blocked"
                    state.cards["t_aaa"]["current_run_id"] = None
                    return self._send(200, {"ok": True, "run_id": run_id, "status": "blocked"})
                if action == "heartbeat":
                    return self._send(200, {"ok": True, "run_id": run_id})
            self._send(404, {"detail": f"unknown POST {u.path}"})

    srv = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    state.url = f"http://127.0.0.1:{srv.server_address[1]}"
    try:
        yield state
    finally:
        srv.shutdown()
        srv.server_close()


@pytest.fixture
def no_sqlite(monkeypatch, tmp_path):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("HERMES_KANBAN_HOME", str(tmp_path / "home"))
    monkeypatch.setattr(kanban_db, "init_db", lambda *a, **k: pytest.fail("local SQLite init_db touched"))
    monkeypatch.setattr(kanban_db_connect, "connect", lambda *a, **k: pytest.fail("local SQLite connect touched"))
    for key in (
        "HERMES_KANBAN_TASK",
        "HERMES_KANBAN_RUN_ID",
        "HERMES_CONTROL_PLANE_URL",
        "HERMES_AURORA_CP_URL",
        "HERMES_AURORA_KANBAN",
        "HERMES_CONTROL_PLANE_TOKEN",
        "HERMES_CP_API_TOKEN",
        "HERMES_AURORA_CP_TOKEN",
        "HERMES_CONTROL_PLANE_CARD_ID",
        "HERMES_CONTROL_PLANE_RUN_ID",
        "HERMES_CONTROL_PLANE_LEASE_TOKEN",
        "HERMES_WORKER_CARD_ROLE",
        "HERMES_DELEGATED_CHILD_CONTEXT",
    ):
        monkeypatch.delenv(key, raising=False)
    return tmp_path


def test_env_aliases_and_precedence():
    assert control_plane.configured_url({}, env={"HERMES_AURORA_CP_URL": "http://aurora:8780/"}) == "http://aurora:8780"
    assert control_plane.configured_url(
        {"control_plane": {"url": "http://cfg"}},
        env={"HERMES_CONTROL_PLANE_URL": "http://primary", "HERMES_AURORA_CP_URL": "http://alias"},
    ) == "http://primary"
    assert control_plane.configured_token({}, env={"HERMES_CP_API_TOKEN": "tok-cp"}) == "tok-cp"
    assert control_plane.configured_token({}, env={"HERMES_AURORA_CP_TOKEN": "tok-aur"}) == "tok-aur"
    assert control_plane.configured_token(
        {},
        env={"HERMES_CONTROL_PLANE_TOKEN": "tok-1", "HERMES_CP_API_TOKEN": "tok-2"},
    ) == "tok-1"


def test_aurora_worker_visibility_stop_nudge_and_mcp_exposure(monkeypatch, no_sqlite):
    from agent import delegation_context, kanban_stop
    from agent.transports.hermes_tools_mcp_server import EXPOSED_TOOLS
    from tools import kanban_tools as kt

    assert "kanban_continue" in EXPOSED_TOOLS
    monkeypatch.setenv("HERMES_CONTROL_PLANE_CARD_ID", "t_aaa")
    monkeypatch.setenv("HERMES_CONTROL_PLANE_RUN_ID", "run-1")
    monkeypatch.setenv("HERMES_CONTROL_PLANE_LEASE_TOKEN", "tok-1")

    assert delegation_context.owned_kanban_task() == "t_aaa"
    assert kt._check_kanban_mode() is True
    assert kt._check_kanban_orchestrator_mode() is False
    assert kt._default_task_id(None) == "t_aaa"
    assert kanban_stop.kanban_stop_nudge_enabled() is True
    assert kanban_stop.session_called_kanban_terminal([
        {"role": "assistant", "tool_calls": [{"function": {"name": "kanban_continue", "arguments": "{}"}}]},
    ]) is True

    scrubbed = delegation_context.scrub_kanban_env(dict(
        HERMES_CONTROL_PLANE_CARD_ID="t_aaa",
        HERMES_CONTROL_PLANE_RUN_ID="run-1",
        HERMES_CONTROL_PLANE_LEASE_TOKEN="tok-1",
        KEEP="1",
    ))
    assert "HERMES_CONTROL_PLANE_CARD_ID" not in scrubbed
    assert "HERMES_CONTROL_PLANE_RUN_ID" not in scrubbed
    assert "HERMES_CONTROL_PLANE_LEASE_TOKEN" not in scrubbed
    assert scrubbed["KEEP"] == "1"


def test_aurora_orchestrator_tools_and_zero_sqlite(aurora_server, monkeypatch, no_sqlite):
    import tools.kanban_tools
    from tools.registry import registry
    assert tools.kanban_tools._TOOLS

    monkeypatch.setenv("HERMES_AURORA_CP_URL", aurora_server.url)
    monkeypatch.setenv("HERMES_CP_API_TOKEN", "worker-secret")

    listed = json.loads(registry.dispatch("kanban_list", {"status": "running", "limit": 10}))
    assert listed["ok"] is True and listed["source"] == "aurora"
    assert [t["id"] for t in listed["tasks"]] == ["t_aaa"]

    bare_show = json.loads(registry.dispatch("kanban_show", {}))
    assert bare_show["current_task"] is None and "kanban_list" in bare_show["hint"]

    shown = json.loads(registry.dispatch("kanban_show", {"task_id": "t_aaa"}))
    assert shown["ok"] is True and shown["task"]["id"] == "t_aaa"

    created = json.loads(registry.dispatch("kanban_create", {
        "title": "Child card",
        "assignee": "worker",
        "parents": ["t_aaa"],
        "lane": "hermes",
    }))
    assert created["ok"] is True and created["task_id"] == "t_new2"

    commented = json.loads(registry.dispatch("kanban_comment", {"task_id": "t_aaa", "body": "progress"}))
    assert commented["ok"] is True

    # Link: child waits on parent -> POST /v1/cards/{child_id}/dependencies {"child_id": parent_id}
    linked = json.loads(registry.dispatch("kanban_link", {"parent_id": "t_aaa", "child_id": "t_bbb"}))
    assert linked["ok"] is True
    assert ("t_bbb", "t_aaa") in aurora_server.dependencies

    unblocked = json.loads(registry.dispatch("kanban_unblock", {"task_id": "t_bbb"}))
    assert unblocked["ok"] is True and aurora_server.cards["t_bbb"]["status"] == "ready"

    # Unleased complete uses PATCH /v1/cards/{id}
    done = json.loads(registry.dispatch("kanban_complete", {"task_id": "t_bbb", "summary": "orchestrator done"}))
    assert done["ok"] is True and aurora_server.cards["t_bbb"]["status"] == "done"

    # Auth header used alias token everywhere
    assert {extra["auth"] for *_x, extra in aurora_server.requests} == {"Bearer worker-secret"}
    assert not list(no_sqlite.rglob("kanban.db"))


def test_aurora_worker_leased_complete_metadata_and_409_fencing(aurora_server, monkeypatch, no_sqlite):
    import tools.kanban_tools
    from tools.registry import registry
    assert tools.kanban_tools._TOOLS

    monkeypatch.setenv("HERMES_AURORA_CP_URL", aurora_server.url)
    monkeypatch.setenv("HERMES_AURORA_CP_TOKEN", "lease-tok-hdr")
    monkeypatch.setenv("HERMES_CONTROL_PLANE_CARD_ID", "t_aaa")
    monkeypatch.setenv("HERMES_CONTROL_PLANE_RUN_ID", aurora_server.run_id)
    monkeypatch.setenv("HERMES_CONTROL_PLANE_LEASE_TOKEN", aurora_server.lease_token)

    # Worker cannot mutate sibling card
    wrong = json.loads(registry.dispatch("kanban_complete", {"task_id": "t_bbb", "summary": "hijack"}))
    assert "error" in wrong and "scoped to task t_aaa" in wrong["error"]

    # 409 conflict fails closed (must NOT fall back to PATCH done)
    aurora_server.fail_lease_complete_409 = True
    conflict = json.loads(registry.dispatch("kanban_complete", {"summary": "too late"}))
    assert conflict["ok"] is False and conflict["status"] == 409
    assert aurora_server.cards["t_aaa"]["status"] == "running"

    # Happy leased complete with metadata attestation
    aurora_server.fail_lease_complete_409 = False
    ok = json.loads(registry.dispatch("kanban_complete", {
        "summary": "verified fix",
        "metadata": {"commit": "abc123"},
    }))
    assert ok["ok"] is True and ok["status"] == "done"
    lease_posts = [extra["body"] for m, p, _q, extra in aurora_server.requests
                   if m == "POST" and p == f"/v1/leases/{aurora_server.run_id}/complete"]
    assert lease_posts[-1]["summary"].startswith("completion-sha256=")
    assert aurora_server.cards["t_aaa"]["metadata"]["completion"]["run_id"] == aurora_server.run_id


def test_aurora_continue_immediate_and_stale_fence_and_wait_probe(aurora_server, monkeypatch, no_sqlite):
    import tools.kanban_tools
    from tools.registry import registry
    assert tools.kanban_tools._TOOLS

    monkeypatch.setenv("HERMES_CONTROL_PLANE_URL", aurora_server.url)
    monkeypatch.setenv("HERMES_CONTROL_PLANE_CARD_ID", "t_aaa")
    monkeypatch.setenv("HERMES_CONTROL_PLANE_RUN_ID", aurora_server.run_id)
    monkeypatch.setenv("HERMES_CONTROL_PLANE_LEASE_TOKEN", aurora_server.lease_token)

    # Immediate continue -> comment + PATCH status='ready' with RunFence
    res1 = json.loads(registry.dispatch("kanban_continue", {"checkpoint": "Step 1 done; next run tests"}))
    assert res1["ok"] is True and res1["status"] == "ready"
    patches = [extra["body"] for m, p, _q, extra in aurora_server.requests
               if m == "PATCH" and p == "/v1/cards/t_aaa"]
    assert patches[-1]["status"] == "ready"
    assert patches[-1]["expected_run_id"] == aurora_server.run_id
    assert patches[-1]["lease_token"] == aurora_server.lease_token

    # Re-arm running for probe-backed wait via kanban_wait -> /waits with explicit wait + wake_check
    aurora_server.cards["t_aaa"]["status"] = "running"
    aurora_server.cards["t_aaa"]["current_run_id"] = aurora_server.run_id
    res2 = json.loads(registry.dispatch("kanban_wait", {
        "wait": {"kind": "github_run", "gh_run_id": 42, "repo": "softmax-universe/daveey-hermes"},
        "deadline_at": "2026-12-03T12:00:00Z",
        "wake_check": "gh run view 42 --json status -q '.status == \"completed\"'",
        "check_every_seconds": 300,
        "note": "Waiting on CI run #42",
    }))
    assert res2["ok"] is True and res2["card"]["status"] == "scheduled"
    wait_posts = [extra["body"] for m, p, _q, extra in aurora_server.requests
                  if m == "POST" and p == "/v1/cards/t_aaa/waits"]
    assert wait_posts[-1]["wake_check"].startswith("gh run view 42")
    assert wait_posts[-1]["wake_every_seconds"] == 300
    assert wait_posts[-1]["expected_run_id"] == aurora_server.run_id
    assert wait_posts[-1]["lease_token"] == aurora_server.lease_token

    # Stale run fence: card now owned by different run -> refuses with zero writes
    aurora_server.cards["t_aaa"]["status"] = "running"
    aurora_server.cards["t_aaa"]["current_run_id"] = "99999999-9999-4999-8999-999999999999"
    before_comments = len(aurora_server.comments)
    stale = json.loads(registry.dispatch("kanban_continue", {"checkpoint": "stale worker"}))
    assert stale["ok"] is False and "no longer holds t_aaa" in stale["error"]
    assert len(aurora_server.comments) == before_comments


@pytest.mark.parametrize("phase", ["starting", "implementing", "testing", "judging", "pr_open", "merge_queue", None])
def test_heartbeat_phase_dispatch_to_cp(aurora_server, monkeypatch, no_sqlite, phase):
    from tools import kanban_tools as kt
    from tools.registry import registry

    monkeypatch.setenv("HERMES_CONTROL_PLANE_URL", aurora_server.url)
    monkeypatch.setenv("HERMES_CONTROL_PLANE_CARD_ID", "t_aaa")
    monkeypatch.setenv("HERMES_CONTROL_PLANE_RUN_ID", aurora_server.run_id)
    monkeypatch.setenv("HERMES_CONTROL_PLANE_LEASE_TOKEN", aurora_server.lease_token)
    args = {"phase": phase, "phase_detail": "x" * 120} if phase else {"note": "alive"}
    result = json.loads(registry.dispatch("kanban_heartbeat", args))
    assert result["ok"] is True
    body = aurora_server.requests[-1][3]["body"]
    assert aurora_server.requests[-1][1] == f"/v1/leases/{aurora_server.run_id}/heartbeat"
    assert body["lease_token"] == aurora_server.lease_token
    if phase:
        assert body["phase"] == phase
        assert body["phase_detail"] == "x" * 120
    else:
        assert "phase" not in body and "phase_detail" not in body


@pytest.mark.parametrize("client_kind", ["aurora", "control_plane"])
@pytest.mark.parametrize("fields, expected", [
    ({}, {}),
    ({"phase": "testing"}, {"phase": "testing"}),
    ({"phase_detail": "orphan"}, {}),
    ({"phase": "testing", "phase_detail": ""}, {"phase": "testing", "phase_detail": ""}),
])
def test_heartbeat_clients_optional_fields(aurora_server, no_sqlite, client_kind, fields, expected):
    from hermes_cli.aurora_kanban import AuroraKanbanClient

    client_type = AuroraKanbanClient if client_kind == "aurora" else control_plane.ControlPlaneClient
    client = client_type(aurora_server.url)
    client.lease_heartbeat(aurora_server.run_id, aurora_server.lease_token, **fields)
    body = aurora_server.requests[-1][3]["body"]
    assert body == {"lease_token": aurora_server.lease_token, **expected}


def test_heartbeat_phase_public_schema():
    from tools.kanban_tools_schemas import KANBAN_HEARTBEAT_SCHEMA

    params = KANBAN_HEARTBEAT_SCHEMA["parameters"]
    assert params["properties"]["phase"]["enum"] == [
        "starting", "implementing", "testing", "judging", "pr_open", "merge_queue",
    ]
    assert params["properties"]["phase_detail"]["maxLength"] == 120
    assert "phase" not in params["required"] and "phase_detail" not in params["required"]


@pytest.mark.parametrize("args, field", [
    ({"phase": "unknown"}, "phase"),
    ({"phase": []}, "phase"),
    ({"phase": "testing", "phase_detail": "x" * 121}, "phase_detail"),
    ({"phase": "testing", "phase_detail": 123}, "phase_detail"),
])
def test_heartbeat_phase_direct_dispatch_rejects_invalid(aurora_server, monkeypatch, no_sqlite, args, field):
    from hermes_cli.kanban_aurora_tools import try_tool_dispatch

    env = {
        "HERMES_CONTROL_PLANE_CARD_ID": "t_aaa",
        "HERMES_CONTROL_PLANE_RUN_ID": aurora_server.run_id,
        "HERMES_CONTROL_PLANE_LEASE_TOKEN": aurora_server.lease_token,
        "HERMES_CONTROL_PLANE_URL": aurora_server.url,
    }
    result = json.loads(try_tool_dispatch("kanban_heartbeat", args, env=env))
    assert result["ok"] is False and field in result["error"]
    assert aurora_server.requests == []


def test_aurora_block_clamps_choices_and_schedule_heartbeat_attach(aurora_server, monkeypatch, no_sqlite):
    from agent.delegation_context import delegated_child_context
    from tools import kanban_tools as kt
    from tools.registry import registry

    monkeypatch.setenv("HERMES_CONTROL_PLANE_URL", aurora_server.url)
    monkeypatch.setenv("HERMES_CONTROL_PLANE_CARD_ID", "t_aaa")
    monkeypatch.setenv("HERMES_CONTROL_PLANE_RUN_ID", aurora_server.run_id)
    monkeypatch.setenv("HERMES_CONTROL_PLANE_LEASE_TOKEN", aurora_server.lease_token)

    # Delegated child cannot mutate Aurora card
    with delegated_child_context():
        refused = json.loads(registry.dispatch("kanban_comment", {"task_id": "t_aaa", "body": "nope"}))
        assert "refused" in refused.get("error", "")

    # Heartbeat uses lease endpoint
    hb = json.loads(registry.dispatch("kanban_heartbeat", {"note": "still compiling"}))
    assert hb["ok"] is True and hb["run_id"] == aurora_server.run_id

    # Attach + list attachments over Aurora REST
    payload = b"hello aurora"
    att = json.loads(registry.dispatch("kanban_attach", {
        "filename": "report.txt",
        "content_base64": base64.b64encode(payload).decode(),
        "content_type": "text/plain",
    }))
    assert att["ok"] is True and att["attachment"]["sha256"] == hashlib.sha256(payload).hexdigest()
    atts = json.loads(registry.dispatch("kanban_attachments", {}))
    assert atts["ok"] is True and len(atts["attachments"]) == 1

    # Clock wait creates a structural wait with zero comment spam (kanban_schedule is retired)
    assert registry.get_schema("kanban_schedule") is None
    comments_before_wait = len(aurora_server.comments)
    clock_wait = json.loads(registry.dispatch("kanban_wait", {
        "wait": {"kind": "clock"},
        "deadline_at": "2026-12-02T00:00:00Z",
        "note": "Hold for release window",
    }))
    assert clock_wait["ok"] is True and clock_wait["card"]["status"] == "scheduled"
    assert len(aurora_server.comments) == comments_before_wait
    clock_req = [extra["body"] for m, p, _q, extra in aurora_server.requests
                 if m == "POST" and p == "/v1/cards/t_aaa/waits"][-1]
    assert clock_req["kind"] == "clock"
    assert clock_req["wake_deadline_at"] == "2026-12-02T00:00:00Z"
    assert clock_req["expected_run_id"] == aurora_server.run_id
    assert clock_req["lease_token"] == aurora_server.lease_token

    # Unstructured human ask via kanban_block is rejected for worker runs in favor of kanban_ask_human
    aurora_server.cards["t_aaa"]["status"] = "running"
    aurora_server.cards["t_aaa"]["current_run_id"] = aurora_server.run_id
    unstructured = json.loads(registry.dispatch("kanban_block", {
        "reason": "Pick rollout option",
        "kind": "needs_input",
    }))
    assert unstructured["ok"] is False and unstructured["code"] == "use_kanban_ask_human"

    # Retired human_request / choices args on kanban_block are rejected before dispatch
    retired_block = json.loads(registry.dispatch("kanban_block", {
        "reason": "Pick rollout option",
        "kind": "transient",
        "choices": [{"label": "A", "value": "a"}],
    }))
    assert "unknown parameter" in retired_block["error"]

    # Operational transient block on kanban_block succeeds via /leases/{run_id}/block
    transient_blk = json.loads(registry.dispatch("kanban_block", {
        "reason": "Upstream 503 during artifact upload",
        "kind": "transient",
    }))
    assert transient_blk["ok"] is True and transient_blk["status"] == "blocked"
    block_req = [extra["body"] for m, p, _q, extra in aurora_server.requests
                 if m == "POST" and p == f"/v1/leases/{aurora_server.run_id}/block"][-1]
    assert block_req["block_kind"] == "transient"

    # End-to-end kanban_ask_human, kanban_wait, and kanban_depend_on over live HTTP ControlPlaneClient
    aurora_server.cards["t_aaa"]["status"] = "running"
    aurora_server.cards["t_aaa"]["current_run_id"] = aurora_server.run_id
    asked = json.loads(registry.dispatch("kanban_ask_human", {
        "ask_kind": "decision",
        "title": "Select rollout target",
        "situation": "Staging validated.",
        "tried": "Ran smoke suite.",
        "why_human": "Owner picks region.",
        "human_authority_reason": "security_boundary_approval",
        "choices": [
            {"id": "west", "label": "us-west-2", "consequence": "Primary region"},
            {"id": "east", "label": "us-east-1", "consequence": "Secondary region"},
        ],
    }))
    assert asked["ok"] is True and aurora_server.cards["t_aaa"]["status"] == "blocked"

    aurora_server.cards["t_aaa"]["status"] = "running"
    aurora_server.cards["t_aaa"]["current_run_id"] = aurora_server.run_id
    waited = json.loads(registry.dispatch("kanban_wait", {
        "wait": {"kind": "github_pr_checks", "repo": "softmax-universe/daveey-hermes", "pr_number": 5075},
        "deadline_at": "2026-12-03T06:00:00Z",
    }))
    assert waited["ok"] is True and aurora_server.cards["t_aaa"]["status"] == "scheduled"

    aurora_server.cards["t_aaa"]["status"] = "running"
    aurora_server.cards["t_aaa"]["current_run_id"] = aurora_server.run_id
    denied_dep = json.loads(registry.dispatch("kanban_depend_on", {
        "prerequisite_card_ids": ["t_bbb"],
    }))
    assert denied_dep["ok"] is False and denied_dep["code"] == "worker_cannot_mutate_dag"
    assert ("t_aaa", "t_bbb") not in aurora_server.dependencies

    monkeypatch.setenv("HERMES_WORKER_CARD_ROLE", "promoter")
    dep = json.loads(registry.dispatch("kanban_depend_on", {
        "prerequisite_card_ids": ["t_bbb"],
    }))
    assert dep["ok"] is True and ("t_aaa", "t_bbb") in aurora_server.dependencies
    monkeypatch.delenv("HERMES_WORKER_CARD_ROLE", raising=False)

    # Runtime hooks never open SQLite under Aurora
    assert kt.register_current_worker_from_env() is True
    assert kt.heartbeat_current_worker_from_env() is False
    assert kt.inject_new_comments_from_env(object()) is False


def test_aurora_comment_reaches_next_worker_request(aurora_server, monkeypatch, no_sqlite):
    """CP-only worker binding, real HTTP read, real steer queue and next-request projection."""
    from copy import deepcopy

    from agent.activity_tracking import ActivityTrackingMixin
    from agent.interrupt_control import InterruptControlMixin
    from agent.turn_iteration_prep import _inject_steer_after_newest_tool_result
    from tools import kanban_tools as kt

    monkeypatch.setenv("HERMES_AURORA_KANBAN", "1")
    monkeypatch.setenv("HERMES_CONTROL_PLANE_URL", aurora_server.url)
    monkeypatch.setenv("HERMES_CONTROL_PLANE_CARD_ID", "t_aaa")
    monkeypatch.setenv("HERMES_CONTROL_PLANE_RUN_ID", aurora_server.run_id)
    monkeypatch.setenv("HERMES_CONTROL_PLANE_LEASE_TOKEN", aurora_server.lease_token)
    aurora_server.cards["t_aaa"]["current_run_started_at"] = "2026-12-09T09:00:00+00:00"
    aurora_server.runs = [{"id": aurora_server.run_id, "worker_id": "pool-worker", "started_at": "2026-12-09T09:00:00+00:00"}]
    # Posted after claim but before the first activity poll: not in the startup prompt.
    aurora_server.comments = [("t_aaa", {
        "id": 1, "author": "default", "author_kind": "agent", "body": "pre-run history",
        "created_at": "2026-12-09T08:59:00+00:00",
    }), ("t_aaa", {
        "id": 2, "author": "default", "author_kind": "agent", "body": "MIDRUN-ACK use v2",
        "created_at": "2026-12-09T09:00:01+00:00",
    })]

    class Worker(ActivityTrackingMixin, InterruptControlMixin):
        def _persist_session_activity_if_due(self):
            pass

    worker = Worker()
    messages = [
        {"role": "system", "content": "fixed system prompt"},
        {"role": "user", "content": "work the card"},
        {"role": "assistant", "content": "", "tool_calls": [{"id": "tc1", "function": {"name": "terminal", "arguments": "{}"}}]},
        {"role": "tool", "tool_call_id": "tc1", "content": "unchanged output"},
    ]
    prefix = deepcopy(messages)
    worker._touch_activity("tool complete")
    worker._aurora_comment_thread.join(timeout=5)
    assert not worker._aurora_comment_thread.is_alive()
    note = worker._drain_pending_steer()
    assert note and "MIDRUN-ACK use v2" in note
    assert "pre-run history" not in note
    _inject_steer_after_newest_tool_result(worker, messages, note)
    assert messages[:-1] == prefix
    assert messages[-1]["role"] == "user" and "MIDRUN-ACK use v2" in messages[-1]["content"]
    assert worker._drain_pending_steer() is None
    assert kt.inject_new_comments_from_env(worker) is False
    assert not list(no_sqlite.rglob("kanban.db"))


def test_explicit_aurora_flag_without_url_never_falls_back(monkeypatch, no_sqlite):
    from hermes_cli import kanban_aurora_tools
    from tools.registry import registry

    monkeypatch.setenv("HERMES_AURORA_KANBAN", "1")
    monkeypatch.setattr(control_plane, "_section", lambda config: {})
    assert kanban_aurora_tools.aurora_tools_enabled()
    result = json.loads(registry.dispatch("kanban_list", {}))
    assert result["ok"] is False and result["source"] == "aurora"
    assert "not configured" in result["error"]
    assert not list(no_sqlite.rglob("kanban.db"))


@pytest.mark.parametrize("missing", ["HERMES_CONTROL_PLANE_RUN_ID", "HERMES_CONTROL_PLANE_LEASE_TOKEN"])
@pytest.mark.parametrize("tool_name", [
    "kanban_complete", "kanban_continue", "kanban_block", "kanban_ask_human",
    "kanban_wait", "kanban_depend_on",
    "kanban_request_review", "kanban_request_changes", "kanban_heartbeat", "kanban_attach",
])
def test_partial_worker_binding_fails_closed(aurora_server, monkeypatch, no_sqlite, missing, tool_name):
    from tools.registry import registry

    monkeypatch.setenv("HERMES_AURORA_CP_URL", aurora_server.url)
    monkeypatch.setenv("HERMES_CONTROL_PLANE_CARD_ID", "t_aaa")
    monkeypatch.setenv("HERMES_CONTROL_PLANE_RUN_ID", aurora_server.run_id)
    monkeypatch.setenv("HERMES_CONTROL_PLANE_LEASE_TOKEN", aurora_server.lease_token)
    if tool_name == "kanban_depend_on":
        monkeypatch.setenv("HERMES_WORKER_CARD_ROLE", "promoter")
    monkeypatch.delenv(missing)
    result = json.loads(registry.dispatch(tool_name, {}))
    assert result["ok"] is False and missing in result["error"]
    assert not aurora_server.requests
    assert not list(no_sqlite.rglob("kanban.db"))


def test_gateway_kanban_watchers_skip_sqlite_when_aurora_configured(monkeypatch, no_sqlite):
    import asyncio
    from gateway.kanban_watchers import GatewayKanbanWatchersMixin

    monkeypatch.setenv("HERMES_AURORA_CP_URL", "http://127.0.0.1:8780")
    monkeypatch.setattr("hermes_cli.config.load_config", lambda: {"kanban": {"notify_in_gateway": True, "dispatch_in_gateway": True}})

    class _DummyRunner(GatewayKanbanWatchersMixin):
        _running = True

    runner = _DummyRunner()
    assert runner._kanban_dispatcher_boot() is None
    asyncio.run(runner._kanban_notifier_watcher(interval=1.0))
    assert not list(no_sqlite.rglob("kanban.db"))


@pytest.mark.parametrize("env_key", ["HERMES_AURORA_KANBAN", "HERMES_AURORA_PRIMARY"])
def test_gateway_kanban_watchers_skip_sqlite_when_aurora_kanban_enabled_without_url(
    monkeypatch, no_sqlite, env_key
):
    import asyncio
    from gateway.kanban_watchers import GatewayKanbanWatchersMixin

    monkeypatch.delenv("HERMES_AURORA_PRIMARY", raising=False)
    monkeypatch.setenv(env_key, "1")
    monkeypatch.setattr("hermes_cli.config.load_config", lambda: {"kanban": {"notify_in_gateway": True, "dispatch_in_gateway": True}})

    class _DummyRunner(GatewayKanbanWatchersMixin):
        _running = True

    runner = _DummyRunner()
    assert runner._kanban_dispatcher_boot() is None
    asyncio.run(runner._kanban_notifier_watcher(interval=1.0))
    assert not list(no_sqlite.rglob("kanban.db"))


def test_aurora_wait_accepts_typed_non_clock_wait_without_wake_check_and_continue_rejects_park(
    aurora_server, monkeypatch, no_sqlite
):
    import tools.kanban_tools
    from tools.registry import registry

    assert tools.kanban_tools._TOOLS
    monkeypatch.setenv("HERMES_CONTROL_PLANE_URL", aurora_server.url)
    monkeypatch.setenv("HERMES_CONTROL_PLANE_CARD_ID", "t_aaa")
    monkeypatch.setenv("HERMES_CONTROL_PLANE_RUN_ID", aurora_server.run_id)
    monkeypatch.setenv("HERMES_CONTROL_PLANE_LEASE_TOKEN", aurora_server.lease_token)

    # 1. merge_queue shorthand wait with NO wake_check succeeds cleanly via /waits
    res_1 = json.loads(
        registry.dispatch(
            "kanban_wait",
            {
                "wait": {"kind": "merge_queue", "target": "softmax-universe/babybear#1513"},
                "deadline_at": "2026-12-03T12:00:00Z",
                "note": "Queued PR #1513 on merge train",
            },
        )
    )
    assert res_1["ok"] is True and res_1["card"]["status"] == "scheduled"
    wait_1 = [
        extra["body"]
        for m, p, _q, extra in aurora_server.requests
        if m == "POST" and p == "/v1/cards/t_aaa/waits"
    ][-1]
    assert "wake_check" not in wait_1
    assert wait_1["kind"] == "merge_queue"
    assert wait_1["repo"] == "softmax-universe/babybear"
    assert wait_1["pr_number"] == 1513
    assert wait_1["target"] == "softmax-universe/babybear#1513"

    # 2. merge_queue PR URL@sha wait with NO wake_check also succeeds
    aurora_server.cards["t_aaa"]["status"] = "running"
    aurora_server.cards["t_aaa"]["current_run_id"] = aurora_server.run_id
    res_2 = json.loads(
        registry.dispatch(
            "kanban_wait",
            {
                "wait": {"kind": "merge_queue", "target": "https://github.com/softmax-universe/babybear/pull/1513@abc1234"},
                "deadline_at": "2026-12-03T16:00:00Z",
                "note": "Waiting on long merge train",
            },
        )
    )
    assert res_2["ok"] is True and res_2["card"]["status"] == "scheduled"
    wait_2 = [
        extra["body"]
        for m, p, _q, extra in aurora_server.requests
        if m == "POST" and p == "/v1/cards/t_aaa/waits"
    ][-1]
    assert "wake_check" not in wait_2
    assert wait_2["kind"] == "merge_queue"
    assert wait_2["repo"] == "softmax-universe/babybear"
    assert wait_2["pr_number"] == 1513
    assert wait_2["git_sha"] == "abc1234"
    assert wait_2["target"] == "https://github.com/softmax-universe/babybear/pull/1513@abc1234"

    # 3. kanban_continue rejects parked wait parameters (directing callers to kanban_wait)
    aurora_server.cards["t_aaa"]["status"] = "running"
    aurora_server.cards["t_aaa"]["current_run_id"] = aurora_server.run_id
    reqs_before = len(aurora_server.requests)
    for bad_cont in (
        {"checkpoint": "Waiting on merge train", "resume_after_seconds": 3600},
        {"checkpoint": "Waiting on merge train", "wait": {"kind": "merge_queue", "target": "owner/repo#1"}},
        {"checkpoint": "Waiting on CI", "wake_check": "gh pr checks 1"},
        {"checkpoint": "Waiting on CI", "awaiting": {"kind": "ci", "ref": "owner/repo#1"}},
        {"checkpoint": "Cooldown", "clock_only": True},
    ):
        err_cont = json.loads(registry.dispatch("kanban_continue", bad_cont))
        assert "error" in err_cont
    assert len(aurora_server.requests) == reqs_before

    # 4. Ephemeral worker wake_check rejected over live registry.dispatch on kanban_wait
    err_out = json.loads(
        registry.dispatch(
            "kanban_wait",
            {
                "wait": {"kind": "merge_queue", "target": "softmax-universe/babybear#1513"},
                "wake_check": "python3 /tmp/hermes-work/deadbeef/work/wake.py",
                "deadline_at": "2026-12-03T12:00:00Z",
            },
        )
    )
    assert err_out["ok"] is False
    assert err_out["code"] == "ephemeral_wake_check_path"
    assert err_out["status"] == 400
    assert len(aurora_server.requests) == reqs_before


@pytest.mark.parametrize("restricted_role", [None, "", "  ", "worker", "builder", "Builder"])
def test_builder_worker_hides_and_rejects_dag_mutation_tools(
    aurora_server, monkeypatch, no_sqlite, restricted_role
):
    from hermes_cli import kanban_aurora_tools as kat
    from tools import kanban_tools as kt
    from tools.registry import invalidate_check_fn_cache, registry
    from tools.schemas import get_tool_definitions

    monkeypatch.setenv("HERMES_AURORA_KANBAN", "1")
    monkeypatch.setenv("HERMES_CONTROL_PLANE_URL", aurora_server.url)
    monkeypatch.setenv("HERMES_CONTROL_PLANE_CARD_ID", "t_aaa")
    monkeypatch.setenv("HERMES_CONTROL_PLANE_RUN_ID", aurora_server.run_id)
    monkeypatch.setenv("HERMES_CONTROL_PLANE_LEASE_TOKEN", aurora_server.lease_token)
    if restricted_role is None:
        monkeypatch.delenv("HERMES_WORKER_CARD_ROLE", raising=False)
    else:
        monkeypatch.setenv("HERMES_WORKER_CARD_ROLE", restricted_role)

    assert kt._is_restricted_builder_worker_env() is True
    assert kat.is_restricted_builder_worker_env() is True

    # 1. Tool registration check_fn hides kanban_create, kanban_depend_on, and kanban_link
    invalidate_check_fn_cache()
    defs = get_tool_definitions(["file"], quiet_mode=True, skip_tool_search_assembly=True)
    visible_kanban = {
        row["function"]["name"]
        for row in defs
        if row["function"]["name"].startswith("kanban_")
    }
    assert {"kanban_show", "kanban_complete", "kanban_block", "kanban_wait", "kanban_ask_human"} <= visible_kanban
    assert not ({"kanban_create", "kanban_depend_on", "kanban_link"} & visible_kanban)

    # 2. Runtime _kanban_handler AND try_tool_dispatch reject all 3 DAG-mutation tools with zero HTTP writes
    before_reqs = len(aurora_server.requests)
    for tool_name, payload in (
        ("kanban_create", {"title": "Ceremony review card", "assignee": "reviewer"}),
        ("kanban_depend_on", {"prerequisite_card_ids": ["t_bbb"]}),
        ("kanban_link", {"parent_id": "t_bbb", "child_id": "t_aaa"}),
    ):
        via_registry = json.loads(registry.dispatch(tool_name, payload))
        assert via_registry["ok"] is False
        assert via_registry["code"] == "worker_cannot_mutate_dag"
        assert via_registry["error"].startswith("worker_cannot_mutate_dag:")

        via_aurora = json.loads(kat.try_tool_dispatch(tool_name, payload) or "{}")
        assert via_aurora["ok"] is False
        assert via_aurora["code"] == "worker_cannot_mutate_dag"
        assert via_aurora["error"].startswith("worker_cannot_mutate_dag:")

    assert len(aurora_server.requests) == before_reqs

    # 3. Error hints recommend kanban_comment / kanban_block instead of kanban_create / kanban_depend_on
    foreign_err = json.loads(kt._handle_complete({"task_id": "t_bbb", "summary": "wrong card"}))
    assert "kanban_create" not in foreign_err["error"]
    assert "kanban_comment" in foreign_err["error"] and "kanban_block" in foreign_err["error"]

    orch_err = json.loads(registry.dispatch("kanban_list", {}))
    assert "kanban_depend_on" not in orch_err["error"]
    assert "kanban_block" in orch_err["error"] and "kanban_comment" in orch_err["error"]


@pytest.mark.parametrize("allowed_role", ["promoter", "orchestrator", "repo-manager"])
def test_dag_mutating_worker_roles_and_local_sqlite_retain_dag_tools(
    aurora_server, monkeypatch, no_sqlite, allowed_role
):
    from tools import kanban_tools as kt
    from tools.registry import invalidate_check_fn_cache, registry
    from tools.schemas import get_tool_definitions

    monkeypatch.setenv("HERMES_AURORA_KANBAN", "1")
    monkeypatch.setenv("HERMES_CONTROL_PLANE_URL", aurora_server.url)
    monkeypatch.setenv("HERMES_CONTROL_PLANE_CARD_ID", "t_aaa")
    monkeypatch.setenv("HERMES_CONTROL_PLANE_RUN_ID", aurora_server.run_id)
    monkeypatch.setenv("HERMES_CONTROL_PLANE_LEASE_TOKEN", aurora_server.lease_token)
    monkeypatch.setenv("HERMES_WORKER_CARD_ROLE", allowed_role)

    assert kt._is_restricted_builder_worker_env() is False
    invalidate_check_fn_cache()
    defs = get_tool_definitions(["file"], quiet_mode=True, skip_tool_search_assembly=True)
    visible_kanban = {
        row["function"]["name"]
        for row in defs
        if row["function"]["name"].startswith("kanban_")
    }
    assert {"kanban_create", "kanban_depend_on", "kanban_link"} <= visible_kanban

    created = json.loads(registry.dispatch("kanban_create", {"title": "Promoted card", "lane": "hermes"}))
    assert created["ok"] is True

    # Local SQLite (HERMES_AURORA_KANBAN=0 and no CP URL) keeps visibility untouched even for default role
    monkeypatch.setenv("HERMES_AURORA_KANBAN", "0")
    monkeypatch.delenv("HERMES_CONTROL_PLANE_URL", raising=False)
    monkeypatch.delenv("HERMES_WORKER_CARD_ROLE", raising=False)
    monkeypatch.setattr(control_plane, "_section", lambda config: {})
    assert kt._is_restricted_builder_worker_env() is False
    invalidate_check_fn_cache()
    sqlite_defs = get_tool_definitions(["file"], quiet_mode=True, skip_tool_search_assembly=True)
    sqlite_kanban = {
        row["function"]["name"]
        for row in sqlite_defs
        if row["function"]["name"].startswith("kanban_")
    }
    assert {"kanban_create", "kanban_depend_on", "kanban_link"} <= sqlite_kanban


def test_worker_card_id_and_role_headers_stamped_on_aurora_clients(aurora_server, monkeypatch, no_sqlite):
    from hermes_cli.aurora_kanban import AuroraKanbanClient
    from hermes_cli.control_plane import ControlPlaneClient

    # Without HERMES_CONTROL_PLANE_CARD_ID, no worker provenance headers are sent
    monkeypatch.delenv("HERMES_CONTROL_PLANE_CARD_ID", raising=False)
    monkeypatch.delenv("HERMES_WORKER_CARD_ROLE", raising=False)
    ControlPlaneClient(aurora_server.url, token="tok").get_card("t_aaa")
    AuroraKanbanClient(aurora_server.url, api_token="tok").get_card("t_aaa")
    assert aurora_server.requests[-2][3]["worker_card_id"] is None
    assert aurora_server.requests[-2][3]["worker_role"] is None
    assert aurora_server.requests[-1][3]["worker_card_id"] is None
    assert aurora_server.requests[-1][3]["worker_role"] is None

    # With HERMES_CONTROL_PLANE_CARD_ID set and role unset/blank, defaults X-Hermes-Worker-Role to 'worker'
    monkeypatch.setenv("HERMES_CONTROL_PLANE_CARD_ID", "t_worker_card")
    monkeypatch.setenv("HERMES_WORKER_CARD_ROLE", "   ")
    ControlPlaneClient(aurora_server.url, token="tok").create_card({"title": "A", "lane": "hermes"})
    AuroraKanbanClient(aurora_server.url, api_token="tok").create_card({"title": "B", "lane": "hermes"})
    assert aurora_server.requests[-2][3]["worker_card_id"] == "t_worker_card"
    assert aurora_server.requests[-2][3]["worker_role"] == "worker"
    assert aurora_server.requests[-1][3]["worker_card_id"] == "t_worker_card"
    assert aurora_server.requests[-1][3]["worker_role"] == "worker"

    # Explicit role ('builder' / 'promoter') propagates verbatim
    monkeypatch.setenv("HERMES_WORKER_CARD_ROLE", "builder")
    AuroraKanbanClient(aurora_server.url, api_token="tok").create_card({"title": "C", "lane": "hermes"})
    assert aurora_server.requests[-1][3]["worker_card_id"] == "t_worker_card"
    assert aurora_server.requests[-1][3]["worker_role"] == "builder"


def test_pre_restart_worker_daemon_falls_back_to_aurora_card_metadata_role(
    aurora_server, monkeypatch, no_sqlite
):
    from hermes_cli import kanban_aurora_tools as kat
    from tools import kanban_tools as kt
    from tools.registry import invalidate_check_fn_cache, registry
    from tools.schemas import get_tool_definitions

    aurora_server.cards["t_promoter"] = {
        "id": "t_promoter",
        "title": "Approved promoter card on pre-restart worker daemon",
        "status": "running",
        "priority": 10,
        "lane": "chromax",
        "current_run_id": aurora_server.run_id,
        "metadata": {"role": "promoter"},
    }
    kat._WORKER_CARD_ROLE_CACHE.clear()
    monkeypatch.setenv("HERMES_AURORA_KANBAN", "1")
    monkeypatch.setenv("HERMES_CONTROL_PLANE_URL", aurora_server.url)
    monkeypatch.setenv("HERMES_CONTROL_PLANE_CARD_ID", "t_promoter")
    monkeypatch.setenv("HERMES_CONTROL_PLANE_RUN_ID", aurora_server.run_id)
    monkeypatch.setenv("HERMES_CONTROL_PLANE_LEASE_TOKEN", aurora_server.lease_token)
    monkeypatch.delenv("HERMES_WORKER_CARD_ROLE", raising=False)

    assert kt._is_restricted_builder_worker_env() is False
    invalidate_check_fn_cache()
    defs = get_tool_definitions(["file"], quiet_mode=True, skip_tool_search_assembly=True)
    visible_kanban = {
        row["function"]["name"]
        for row in defs
        if row["function"]["name"].startswith("kanban_")
    }
    assert {"kanban_create", "kanban_depend_on", "kanban_link"} <= visible_kanban

    # Repeated checks hit the in-process (base_url, card_id) role cache without re-fetching
    assert kt._is_restricted_builder_worker_env() is False
    get_reqs_before_create = [
        (m, p) for m, p, _q, _extra in aurora_server.requests if m == "GET" and p == "/v1/cards/t_promoter"
    ]
    assert len(get_reqs_before_create) == 1

    created = json.loads(registry.dispatch("kanban_create", {"title": "Approved builder slice", "lane": "chromax"}))
    assert created["ok"] is True
    post_reqs = [
        extra for m, p, _q, extra in aurora_server.requests if m == "POST" and p == "/v1/cards"
    ]
    assert post_reqs[-1]["worker_card_id"] == "t_promoter"
    assert post_reqs[-1]["worker_role"] == "promoter"

    # Transient lookup errors (e.g. missing card 404 / timeout) degrade safely without poisoning the cache
    monkeypatch.setenv("HERMES_CONTROL_PLANE_CARD_ID", "t_transient_promoter")
    assert kt._is_restricted_builder_worker_env() is True
    assert (aurora_server.url.rstrip("/"), "t_transient_promoter") not in kat._WORKER_CARD_ROLE_CACHE
    aurora_server.cards["t_transient_promoter"] = {
        "id": "t_transient_promoter",
        "title": "Recovered promoter card",
        "status": "running",
        "priority": 10,
        "lane": "chromax",
        "current_run_id": aurora_server.run_id,
        "metadata": {"role": "promoter"},
    }
    assert kt._is_restricted_builder_worker_env() is False
