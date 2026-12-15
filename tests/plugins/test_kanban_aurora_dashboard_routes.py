"""Regression tests for Aurora Kanban delegation in plugins/kanban/dashboard/plugin_api.py."""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path
import sys
import time
from typing import Any, Mapping

from fastapi import FastAPI
from fastapi.testclient import TestClient
import pytest

from hermes_cli import aurora_kanban as ak
from hermes_cli import kanban_db_connect as kbc


def _load_plugin_router():
    repo_root = Path(__file__).resolve().parents[2]
    plugin_file = repo_root / "plugins" / "kanban" / "dashboard" / "plugin_api.py"
    spec = importlib.util.spec_from_file_location("hermes_dashboard_plugin_kanban_aurora_test", plugin_file)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod.router


class _FakeAuroraClient:
    def __init__(self) -> None:
        self.base_url = "http://127.0.0.1:8780"
        self.cards: dict[str, dict[str, Any]] = {
            "t_open_1": {
                "id": "t_open_1",
                "title": "Fix always-on canary",
                "body": "Route Kanban dashboard through Aurora",
                "lane": "hermes",
                "tenant": "hermes",
                "status": "ready",
                "priority": 5,
                "assignee": "default",
                "created_at": "2026-12-07T20:00:00Z",
                "updated_at": "2026-12-07T20:05:00Z",
                "metadata": {"workflow_template_id": "wf_ship", "current_step_key": "implement"},
            },
            "t_run_1": {
                "id": "t_run_1",
                "title": "Running worker card",
                "body": "Active lease",
                "lane": "default",
                "tenant": "default",
                "status": "running",
                "priority": 10,
                "assignee": "ops",
                "current_run_id": "run_uuid_1",
                "lease_owner": "worker-a1",
                "lease_expires_at": "2026-12-07T21:30:00Z",
                "started_at": "2026-12-07T21:00:00Z",
                "current_run_started_at": "2026-12-07T21:00:00Z",
                "last_heartbeat_at": "2026-12-07T21:10:00Z",
                "created_at": "2026-12-07T20:50:00Z",
                "updated_at": "2026-12-07T21:10:00Z",
                "max_runtime_seconds": 2700,
                "metadata": {},
            },
            "t_done_1": {
                "id": "t_done_1",
                "title": "Completed card",
                "body": "Shipped",
                "lane": "hermes",
                "tenant": "hermes",
                "status": "done",
                "priority": 1,
                "assignee": "default",
                "completed_at": "2026-12-07T20:30:00Z",
                "created_at": "2026-12-07T19:00:00Z",
                "updated_at": "2026-12-07T20:30:00Z",
                "result": "Merged",
                "metadata": {},
            },
        }
        self.actions: list[tuple[str, str, str | None]] = []
        self.comments: list[tuple[str, str, str]] = []
        self.links: list[tuple[str, str]] = []

    def list_cards(
        self,
        *,
        status: str | None = None,
        lane: str | None = None,
        owning_session_id: str | None = None,
        include_terminal: bool = False,
        limit: int = 500,
        offset: int = 0,
        tenant: str | None = None,
        include_archived: bool = False,
    ) -> list[dict[str, Any]]:
        rows = list(self.cards.values())
        if status:
            rows = [c for c in rows if c.get("status") == status]
        elif not include_terminal:
            rows = [c for c in rows if c.get("status") not in ("done", "archived", "cancelled")]
        if lane:
            rows = [c for c in rows if c.get("lane") == lane]
        if tenant:
            rows = [c for c in rows if (c.get("tenant") or c.get("lane")) == tenant]
        return rows[offset : offset + limit]

    def list_board_cards(self, *, include_terminal=True) -> list[dict[str, Any]]:
        return self.list_cards(include_terminal=include_terminal, limit=len(self.cards))

    def list_board_done_cards(self, *, done_limit, tenant=None, workflow_template_id=None, current_step_key=None):
        rows = self.list_cards(status="done", include_terminal=True, limit=len(self.cards), tenant=tenant)
        for name, value in (("workflow_template_id", workflow_template_id), ("current_step_key", current_step_key)):
            if value is not None:
                rows = [c for c in rows if c.get(name, c.get("metadata", {}).get(name)) == value]
        rows.sort(key=lambda c: (c.get("completed_at") or "", c["id"]), reverse=True)
        return {"cards": rows[:done_limit], "total": len(rows)}

    def list_board_choices(self):
        return {
            "tenants": sorted({c.get("tenant") or c.get("lane") or "default" for c in self.cards.values()}),
            "assignees": sorted({c["assignee"] for c in self.cards.values()
                                 if c.get("assignee") and c.get("status") == "done"}),
        }

    def list_lanes(self) -> list[dict[str, Any]]:
        return [
            {"name": "default", "target_share_pct": 50, "paused": False, "require_human_approval": False, "running": 1, "ready": 0, "blocked": 0},
            {"name": "hermes", "target_share_pct": 50, "paused": False, "require_human_approval": True, "running": 0, "ready": 1, "blocked": 0},
        ]

    def list_workers(self) -> list[dict[str, Any]]:
        return [{"worker_id": "worker-a1", "status": "online", "max_slots": 4}]

    def get_card(self, card_id: str) -> dict[str, Any]:
        if card_id not in self.cards:
            raise ak.AuroraKanbanError(404, f"Card {card_id} not found")
        return {
            "card": dict(self.cards[card_id]),
            "runs": [
                {"id": "run_uuid_1", "worker_id": "worker-a1", "status": "running", "outcome": None, "started_at": "2026-12-07T21:00:00Z"},
                {"id": "run_uuid_0", "worker_id": "worker-a2", "status": "failed", "outcome": "failed", "started_at": "2026-12-07T20:00:00Z"},
            ],
            "comments": [{"id": 1, "author": "user", "body": "Initial note", "created_at": "2026-12-07T20:01:00Z"}],
            "dependencies": [p for p, c in self.links if c == card_id],
        }

    def create_card(self, payload: Mapping[str, Any]) -> dict[str, Any]:
        cid = f"t_new_{len(self.cards) + 1}"
        card = {
            "id": cid,
            "title": payload["title"],
            "body": payload.get("body") or "",
            "lane": payload.get("lane") or "default",
            "tenant": payload.get("tenant") or payload.get("lane") or "default",
            "status": payload.get("status") or "ready",
            "priority": int(payload.get("priority") or 0),
            "assignee": payload.get("assignee"),
            "created_by": payload.get("created_by") or "dashboard",
            "created_at": "2026-12-07T21:15:00Z",
            "updated_at": "2026-12-07T21:15:00Z",
            "metadata": dict(payload.get("metadata") or {}),
        }
        self.cards[cid] = card
        return {"created": True, "card": card}

    def update_card(self, card_id: str, payload: Mapping[str, Any]) -> dict[str, Any]:
        if card_id not in self.cards:
            raise ak.AuroraKanbanError(404, f"Card {card_id} not found")
        card = self.cards[card_id]
        for k, v in payload.items():
            # Mirror real Aurora CP (_cards_mutations.py:835): None fields are ignored; "" clears nullable strings.
            if k != "actor" and v is not None:
                if k in ("assignee", "model_override", "provider_override", "reasoning_effort") and v == "":
                    card[k] = None
                else:
                    card[k] = v
        return {"card": dict(card)}

    def card_action(self, card_id: str, action: str, *, actor: str = "user", note: str | None = None) -> dict[str, Any]:
        if card_id not in self.cards:
            raise ak.AuroraKanbanError(404, f"Card {card_id} not found")
        self.actions.append((card_id, action, note))
        if action == "archive":
            self.cards[card_id]["status"] = "archived"
        elif action in ("reclaim", "release"):
            self.cards[card_id]["status"] = "ready"
        return {"card": dict(self.cards[card_id])}

    def add_comment(self, card_id: str, body: str, *, author: str = "user") -> dict[str, Any]:
        if card_id not in self.cards:
            raise ak.AuroraKanbanError(404, f"Card {card_id} not found")
        self.comments.append((card_id, author, body))
        return {"comment": {"id": len(self.comments) + 1, "author": author, "body": body, "created_at": "2026-12-07T21:20:00Z"}}

    def add_dependency(self, waiting_card_id: str, prerequisite_card_id: str) -> dict[str, Any]:
        self.links.append((prerequisite_card_id, waiting_card_id))
        self.cards[waiting_card_id]["status"] = "blocked"
        return {"card": dict(self.cards[waiting_card_id])}

    def remove_dependency(self, waiting_card_id: str, prerequisite_card_id: str) -> dict[str, Any]:
        self.links = [(p, c) for p, c in self.links if (p, c) != (prerequisite_card_id, waiting_card_id)]
        return {"card": dict(self.cards[waiting_card_id])}

    def list_attachments(self, card_id: str) -> list[dict[str, Any]]:
        return [{"id": "att_1", "filename": "trace.log", "size": 42}]


def test_boards_uses_complete_open_summary_not_full_card_inventory(aurora_client_env, monkeypatch):
    client, fake, _home = aurora_client_env
    calls = []

    def summaries(*, include_terminal):
        calls.append(include_terminal)
        return [{"id": f"t_{i}", "lane": "hermes", "status": "blocked"} for i in range(501)]

    monkeypatch.setattr(fake, "list_board_cards", summaries)
    monkeypatch.setattr(fake, "list_cards", lambda **kw: pytest.fail("menu fetched full card bodies"))
    response = client.get("/api/plugins/kanban/boards")
    assert response.status_code == 200
    boards = {b["slug"]: b for b in response.json()["boards"]}
    assert boards["hermes"]["counts"]["blocked"] == 501
    assert boards["default"]["total"] == 501
    assert calls == [False]


@pytest.fixture
def aurora_client_env(tmp_path, monkeypatch):
    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setenv("HERMES_AURORA_KANBAN", "1")
    monkeypatch.setenv("HERMES_AURORA_PRIMARY", "0")
    ak.invalidate_kanban_cache()

    fake = _FakeAuroraClient()
    monkeypatch.setattr(ak, "AuroraKanbanClient", lambda *a, **kw: fake)
    monkeypatch.setattr(
        kbc,
        "connect",
        lambda *a, **kw: (_ for _ in ()).throw(AssertionError("SQLite kbc.connect must never run under Aurora")),
    )

    app = FastAPI()
    app.include_router(_load_plugin_router(), prefix="/api/plugins/kanban")
    with TestClient(app) as tc:
        yield tc, fake, home


def test_aurora_board_reads_and_filters_never_touch_sqlite(aurora_client_env):
    client, _fake, home = aurora_client_env

    resp = client.get("/api/plugins/kanban/board")
    assert resp.status_code == 200, resp.text
    board = resp.json()
    assert board["source"] == "aurora"
    by_col = {c["name"]: c["tasks"] for c in board["columns"]}
    assert [t["id"] for t in by_col["ready"]] == ["t_open_1"]
    assert [t["id"] for t in by_col["running"]] == ["t_run_1"]
    assert [t["id"] for t in by_col["done"]] == ["t_done_1"]
    assert "default" in board["assignees"]
    assert not (home / "kanban.db").exists()

    # Workflow filter stays on Aurora instead of falling back to SQLite.
    wf_resp = client.get("/api/plugins/kanban/board?workflow_template_id=wf_ship&current_step_key=implement")
    assert wf_resp.status_code == 200
    wf_cols = {c["name"]: c["tasks"] for c in wf_resp.json()["columns"]}
    assert [t["id"] for t in wf_cols["ready"]] == ["t_open_1"]
    assert wf_cols["running"] == []

    boards_resp = client.get("/api/plugins/kanban/boards")
    assert boards_resp.status_code == 200
    slugs = [b["slug"] for b in boards_resp.json()["boards"]]
    assert slugs == ["default", "hermes"]

    stats_resp = client.get("/api/plugins/kanban/stats")
    assert stats_resp.status_code == 200
    stats = stats_resp.json()
    assert stats["source"] == "aurora"
    assert stats["by_status"]["ready"] == 1
    assert stats["by_status"]["running"] == 1
    assert stats["by_status"]["done"] == 1

    assignees_resp = client.get("/api/plugins/kanban/assignees")
    assert assignees_resp.status_code == 200
    names = [a["name"] for a in assignees_resp.json()["assignees"]]
    assert {"default", "ops"} <= set(names)


def test_board_metadata_projection_keeps_attention_and_full_drawer(aurora_client_env):
    client, fake, _home = aurora_client_env
    metadata = {"continuation": {"checkpoint": "x" * 4096},
                "workflow_template_id": "wf_ship", "current_step_key": "implement"}
    fake.cards["t_open_1"]["metadata"] = metadata
    fake.cards["t_open_1"].update(status="blocked", red=True,
        blocking_question="Approve bounded operation?", blocking_choices=[{"id": "yes", "label": "Yes"}])
    response = client.get("/api/plugins/kanban/board?workflow_template_id=wf_ship&current_step_key=implement")
    assert response.status_code == 200
    task = next(t for col in response.json()["columns"] for t in col["tasks"])
    assert task["id"] == "t_open_1"
    assert task["needs_you"] is True
    assert task["human_request"]["question"] == "Approve bounded operation?"
    assert task["human_request"]["choices"] == [{"id": "yes", "label": "Yes"}]
    assert task["metadata"] == {"workflow_template_id": "wf_ship", "current_step_key": "implement"}
    assert task["metadata_omitted"] is True
    detail = client.get("/api/plugins/kanban/tasks/t_open_1")
    assert detail.status_code == 200
    assert detail.json()["task"]["metadata"] == metadata
    assert "metadata_omitted" not in detail.json()["task"]
    assert fake.cards["t_open_1"]["metadata"] == metadata


def test_aurora_task_crud_links_bulk_and_aux_routes(aurora_client_env):
    client, fake, home = aurora_client_env

    long_body = ("Detailed implementation specification line with context and acceptance criteria.\n" * 10).strip()
    long_result = ("Completed verification summary with full artifact and test output details. " * 10).strip()
    assert len(long_body) > 500
    assert len(long_result) > 500

    created = client.post(
        "/api/plugins/kanban/tasks",
        json={"title": "New Aurora card", "body": long_body, "priority": 4, "tenant": "hermes", "assignee": "default"},
    )
    assert created.status_code == 200, created.text
    new_id = created.json()["task"]["id"]
    assert created.json()["task"]["body"] == long_body
    assert "body_truncated" not in created.json()["task"]
    fake.cards[new_id]["result"] = long_result

    # Board list view keeps 120-char card previews, while GET /tasks/{id} returns full untruncated drawer fields.
    board_tasks = [t for col in client.get("/api/plugins/kanban/board").json()["columns"] for t in col["tasks"] if t["id"] == new_id]
    assert len(board_tasks) == 1
    assert len(board_tasks[0]["body"]) == 120
    assert board_tasks[0].get("body_truncated") is True

    link_resp = client.post("/api/plugins/kanban/links", json={"parent_id": "t_open_1", "child_id": new_id})
    assert link_resp.status_code == 200
    assert link_resp.json()["gated"] is True

    detail = client.get(f"/api/plugins/kanban/tasks/{new_id}?run_state_type=status&run_state_name=running")
    assert detail.status_code == 200
    detail_json = detail.json()
    assert detail_json["task"]["body"] == long_body
    assert detail_json["task"]["latest_summary"] == long_result
    assert "body_truncated" not in detail_json["task"]
    assert detail_json["links"]["parents"] == ["t_open_1"]
    assert [r["id"] for r in detail_json["runs"]] == ["run_uuid_1"]

    unlink_resp = client.delete(f"/api/plugins/kanban/links?parent_id=t_open_1&child_id={new_id}")
    assert unlink_resp.status_code == 200

    edited_body = long_body + "\nAppended drawer note."
    patched = client.patch(
        f"/api/plugins/kanban/tasks/{new_id}",
        json={"title": "Renamed card", "body": edited_body, "priority": 8, "clear_model_override": True},
    )
    assert patched.status_code == 200
    assert patched.json()["task"]["title"] == "Renamed card"
    assert patched.json()["task"]["body"] == edited_body
    assert "body_truncated" not in patched.json()["task"]
    assert fake.cards[new_id]["body"] == edited_body

    bad_status = client.patch(f"/api/plugins/kanban/tasks/{new_id}", json={"status": "running"})
    assert bad_status.status_code == 400

    comment_resp = client.post(f"/api/plugins/kanban/tasks/{new_id}/comments", json={"body": "LGTM"})
    assert comment_resp.status_code == 200
    assert fake.comments[-1] == (new_id, "dashboard", "LGTM")

    reclaim_resp = client.post("/api/plugins/kanban/tasks/t_run_1/reclaim", json={"reason": "stuck"})
    assert reclaim_resp.status_code == 200
    assert ("t_run_1", "reclaim", "stuck") in fake.actions

    reassign_resp = client.post(
        f"/api/plugins/kanban/tasks/{new_id}/reassign",
        json={"profile": "ops", "reclaim_first": False},
    )
    assert reassign_resp.status_code == 200
    assert fake.cards[new_id]["assignee"] == "ops"

    # Unassigning via reassign ("" or None) sends "" to CP so real CP clears assignee instead of ignoring None.
    unassign_resp = client.post(
        f"/api/plugins/kanban/tasks/{new_id}/reassign",
        json={"profile": "", "reclaim_first": False},
    )
    assert unassign_resp.status_code == 200
    assert unassign_resp.json()["assignee"] is None
    assert fake.cards[new_id]["assignee"] is None

    # Re-set assignee, then clear via bulk update {"assignee": ""}.
    client.post(f"/api/plugins/kanban/tasks/{new_id}/reassign", json={"profile": "ops", "reclaim_first": False})
    assert fake.cards[new_id]["assignee"] == "ops"
    bulk_unassign = client.post(
        "/api/plugins/kanban/tasks/bulk",
        json={"ids": [new_id], "assignee": ""},
    )
    assert bulk_unassign.status_code == 200
    assert fake.cards[new_id]["assignee"] is None

    bulk_resp = client.post(
        "/api/plugins/kanban/tasks/bulk",
        json={"ids": [new_id, "t_missing"], "priority": 2, "archive": True},
    )
    assert bulk_resp.status_code == 200
    results = {r["id"]: r for r in bulk_resp.json()["results"]}
    assert results[new_id]["ok"] is True
    assert results["t_missing"]["ok"] is False

    del_resp = client.delete("/api/plugins/kanban/tasks/t_open_1")
    assert del_resp.status_code == 200
    assert fake.cards["t_open_1"]["status"] == "archived"

    assert client.get(f"/api/plugins/kanban/tasks/{new_id}/attachments").status_code == 200
    assert client.get(f"/api/plugins/kanban/tasks/{new_id}/log").json()["exists"] is False
    assert client.get("/api/plugins/kanban/diagnostics").json()["count"] == 0
    assert client.get("/api/plugins/kanban/workers/active").json()["count"] == 0
    assert client.get("/api/plugins/kanban/config").json()["source"] == "aurora"
    assert client.get(f"/api/plugins/kanban/home-channels?task_id={new_id}").status_code == 200
    assert client.post("/api/plugins/kanban/dispatch").json()["source"] == "aurora"
    assert client.post(f"/api/plugins/kanban/tasks/{new_id}/specify", json={}).json()["ok"] is False
    assert client.post(f"/api/plugins/kanban/tasks/{new_id}/decompose", json={}).json()["ok"] is False
    assert client.post("/api/plugins/kanban/boards/hermes/switch").json()["current"] == "hermes"
    assert not (home / "kanban.db").exists()


def test_aurora_errors_never_fallback_to_sqlite_and_local_only_routes_refuse(aurora_client_env, monkeypatch):
    client, fake, home = aurora_client_env

    # 404 from Aurora maps to HTTP 404, never SQLite.
    assert client.get("/api/plugins/kanban/tasks/t_nonexistent").status_code == 404

    # Local-only SQLite mutations fail closed with 404/409.
    assert client.post("/api/plugins/kanban/boards", json={"slug": "local-board"}).status_code == 409
    assert client.patch("/api/plugins/kanban/boards/default", json={"name": "New"}).status_code == 409
    assert client.delete("/api/plugins/kanban/boards/default").status_code == 409
    assert client.post("/api/plugins/kanban/boards/default/export", json={}).status_code == 409
    assert client.post("/api/plugins/kanban/boards/import", json={"archive": "/nonexistent.tar.gz"}).status_code == 409
    assert client.get("/api/plugins/kanban/runs/1").status_code == 404
    assert client.post("/api/plugins/kanban/runs/1/terminate", json={}).status_code == 409
    assert client.get("/api/plugins/kanban/attachments/1").status_code == 404
    assert client.delete("/api/plugins/kanban/attachments/1").status_code == 409

    # Upstream Aurora outage maps to HTTP 503 even when HERMES_AURORA_PRIMARY=0 (zero SQLite fallback).
    monkeypatch.setattr(fake, "list_cards", lambda **kw: (_ for _ in ()).throw(ak.AuroraKanbanError(502, "CP down")))
    outage = client.get("/api/plugins/kanban/board")
    assert outage.status_code == 503
    assert "Aurora kanban get_board unavailable" in outage.json()["detail"]
    assert not (home / "kanban.db").exists()


def test_aurora_events_websocket_never_opens_sqlite(aurora_client_env, monkeypatch):
    client, _fake, home = aurora_client_env
    from hermes_cli import web_server_chat as _ws

    monkeypatch.setattr(_ws, "_ws_auth_ok", lambda ws: True)
    monkeypatch.setattr(_ws, "_ws_request_is_allowed", lambda ws: True)
    with client.websocket_connect("/api/plugins/kanban/events?board=default"):
        pass
    assert not (home / "kanban.db").exists()


def test_aurora_board_bounds_done_payload_and_cp_queries(aurora_client_env, monkeypatch):
    """Guard against regressions (e.g. f8023ac51f63) that dump all terminal cards on GET /board."""
    client, fake, _home = aurora_client_env
    body_blob = "x" * 2048
    for i in range(2500):
        cid = f"t_done_bulk_{i:04d}"
        fake.cards[cid] = {
            "id": cid,
            "title": f"Completed card {i}",
            "body": body_blob,
            "lane": "hermes",
            "tenant": "hermes",
            "status": "done",
            "priority": 0,
            "assignee": "default",
            "completed_at": f"2026-12-07T{i // 3600:02d}:{(i // 60) % 60:02d}:{i % 60:02d}Z",
            "created_at": "2026-12-07T00:00:00Z",
            "updated_at": "2026-12-07T00:00:00Z",
            "metadata": {},
        }

    # Open/blocked cards are the board's live set and are never truncated, so
    # their serialization cost must stay bounded too: 500 of them, each with a
    # realistic body, have to come back inside the same payload budget.
    open_total = 500
    for i in range(open_total):
        cid = f"t_open_bulk_{i:04d}"
        fake.cards[cid] = {
            "id": cid,
            "title": f"Live card {i}",
            "body": "y" * 512,
            "lane": "hermes",
            "tenant": "hermes",
            "status": "blocked" if i % 2 else "ready",
            "priority": i % 5,
            "assignee": None,
            "created_at": "2026-12-07T00:00:00Z",
            "updated_at": "2026-12-07T00:00:00Z",
            "metadata": {},
        }

    calls: list[dict[str, Any]] = []
    orig_list_cards = fake.list_cards

    def _spy_list_cards(**kwargs: Any) -> list[dict[str, Any]]:
        calls.append(dict(kwargs))
        return orig_list_cards(**kwargs)

    monkeypatch.setattr(fake, "list_cards", _spy_list_cards)

    resp = client.get("/api/plugins/kanban/board")
    assert resp.status_code == 200
    assert len(resp.content) < 2 * 1024 * 1024, (
        f"GET /api/plugins/kanban/board payload {len(resp.content)} bytes exceeded 2 MiB budget"
    )
    payload = resp.json()
    assert payload["source"] == "aurora"
    done_col = next(c for c in payload["columns"] if c["name"] == "done")
    assert len(done_col["tasks"]) <= 80
    assert payload.get("done_truncated") is True
    live = [
        t
        for c in payload["columns"]
        if c["name"] != "done"
        for t in c["tasks"]
        if t["id"].startswith("t_open_bulk_")
    ]
    assert len(live) == open_total  # live cards are never dropped to fit the budget
    # Serializing the live set must stay cheap (the payload is rebuilt on every
    # cache miss): 500 open/blocked cards in well under a quarter second.
    started = time.perf_counter()
    encoded = json.dumps(payload, default=str)
    serialize_ms = (time.perf_counter() - started) * 1000
    assert serialize_ms < 250, f"board payload serialization took {serialize_ms:.0f}ms (budget 250ms)"
    assert len(encoded) < 2 * 1024 * 1024

    assert payload["done_total"] == 2501
    assert len(calls) == 2
    assert calls[0]["include_terminal"] is False
    assert calls[1]["status"] == "done"
    # Cursor transport bounds are covered by the real HTTP board suite. This
    # adapter fixture checks that display polling does not repeat the inventory.
    again = client.get("/api/plugins/kanban/board")
    assert again.status_code == 200
    assert len(calls) == 2
