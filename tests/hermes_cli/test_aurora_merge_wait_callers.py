"""Receiving CLI/tool coverage for native merge and squash-aware ancestry waits."""
from __future__ import annotations

from argparse import Namespace
import json

import pytest

from hermes_cli import aurora_kanban as ak
from hermes_cli import aurora_kanban_dispatch as akd
from tests.hermes_cli import test_aurora_structural_tools as helpers


@pytest.mark.parametrize("surface", ["tool", "cli"])
@pytest.mark.parametrize("wait", [
    {"kind": "github_pr_merged", "target": "example/project#42"},
    {"kind": "github_pr_merged", "repo": "example/project", "pr_number": 42},
    {"kind": "git_ancestor", "repo": "example/project", "git_sha": "abc1234", "branch": "release", "pr_number": 42},
    {"kind": "git_ancestor", "target": "example/project@abc1234"},
])
def test_native_merge_wait_reaches_cp(surface, wait, monkeypatch):
    cp = helpers._StrictContractCP()
    env = helpers._leased_env()
    if surface == "tool":
        out = json.loads(ak.try_tool_dispatch("kanban_wait", {
            "wait": wait, "deadline_at": "2026-12-05T12:00:00Z", "watch": True,
        }, client=cp, env=env))
        assert out["ok"] is True
    else:
        for key, value in env.items():
            monkeypatch.setenv(key, value)
        assert akd.try_cli_dispatch("schedule", Namespace(
            task_id="t_card1", wait=json.dumps(wait), until="2026-12-05T12:00:00Z",
            watch=True, json=True,
        ), client=cp) == 0
    bodies = [b for m, p, b in cp.calls if m == "POST" and p == "/v1/cards/t_card1/waits"]
    assert len(bodies) == 1
    body = bodies[0]
    assert body["kind"] == wait["kind"]
    assert body["repo"] == "example/project"
    assert body.get("pr_number") == (None if "@" in wait.get("target", "") else 42)
    assert body is not None
    if surface == "tool":
        assert body["expected_run_id"] == helpers.RUN_UUID
        assert body["lease_token"] == helpers.LEASE_UUID
        assert body["session_id"] == "sess-struct"
        assert body["watch"] is True
    else:
        # Operator CLI retains its unleased replacement contract.
        assert "expected_run_id" not in body
        assert "lease_token" not in body
        assert body["replace_existing"] is True
        assert "watch" not in body
    assert "wake_check" not in body
    if wait["kind"] == "git_ancestor":
        assert body["git_sha"] == "abc1234"
        assert body.get("branch") == wait.get("branch")


@pytest.mark.parametrize("surface", ["tool", "cli"])
@pytest.mark.parametrize("wait", [
    {"kind": "github_pr_merged", "target": "example/project#42"},
    {"kind": "git_ancestor", "repo": "example/project", "git_sha": "abc1234", "pr_number": 42},
])
def test_native_merge_wait_json_on_http_wire(surface, wait, monkeypatch):
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    import threading

    received = []

    class Receiver(BaseHTTPRequestHandler):
        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            received.append((self.path, body))
            encoded = json.dumps({"wait": {**body, "state": "waiting"}, "card": {
                "id": "t_card1", "status": "scheduled", "metadata": {},
            }}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(encoded)))
            self.end_headers()
            self.wfile.write(encoded)

        def log_message(self, format, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Receiver)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        client = ak.AuroraKanbanClient(f"http://127.0.0.1:{server.server_port}", api_token="test-tok")
        if surface == "tool":
            result = json.loads(ak.try_tool_dispatch("kanban_wait", {
                "wait": wait, "deadline_at": "2026-12-05T12:00:00Z",
            }, client=client, env=helpers._leased_env()) or "{}")
            assert result["ok"] is True
        else:
            for key, value in helpers._leased_env().items():
                monkeypatch.setenv(key, value)
            assert akd.try_cli_dispatch("schedule", Namespace(
                task_id="t_card1", wait=json.dumps(wait), until="2026-12-05T12:00:00Z", json=True,
            ), client=client) == 0
        assert len(received) == 1
        path, body = received[0]
        assert path == "/v1/cards/t_card1/waits"
        helpers.validate_strict_cp_create_wait_payload(body)
        assert body["kind"] == wait["kind"]
        assert body["repo"] == "example/project"
        assert body["pr_number"] == 42
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)
        assert not thread.is_alive()


@pytest.mark.parametrize("surface", ["tool", "cli"])
@pytest.mark.parametrize("kind", ["github_pr_merged", "git_ancestor"])
@pytest.mark.parametrize("bad", [True, False, 0, -1, 1.5, "42", "", [], {}])
def test_malformed_pr_number_rejected_before_cp(surface, kind, bad, monkeypatch):
    cp = helpers._StrictContractCP()
    wait = {"kind": kind, "repo": "example/project", "pr_number": bad}
    wait["target"] = "example/project#42" if kind == "github_pr_merged" else "example/project@abc1234"
    if surface == "tool":
        out = json.loads(ak.try_tool_dispatch("kanban_wait", {
            "wait": wait, "deadline_at": "2026-12-05T12:00:00Z",
        }, client=cp, env=helpers._leased_env()))
        assert out["ok"] is False
        assert out["status"] == 400
    else:
        for key, value in helpers._leased_env().items():
            monkeypatch.setenv(key, value)
        assert akd.try_cli_dispatch("schedule", Namespace(
            task_id="t_card1", wait=json.dumps(wait), until="2026-12-05T12:00:00Z", json=True,
        ), client=cp) == 2
    assert not cp.calls


@pytest.mark.parametrize("fields", [
    {},
    {"repo": "example/project"},
    {"repo": "invalid", "pr_number": 42},
    {"repo": ["example/project"], "pr_number": 42},
    {"target": "example/project#42", "repo": "other/project"},
    {"target": "example/project#42", "pr_number": 43},
])
def test_merge_wait_requires_consistent_explicit_identity(fields):
    cp = helpers._StrictContractCP()
    out = json.loads(ak.try_tool_dispatch("kanban_wait", {
        "wait": {"kind": "github_pr_merged", **fields}, "deadline_at": "2026-12-05T12:00:00Z",
    }, client=cp, env=helpers._leased_env()) or "{}")
    assert out["ok"] is False
    assert out["status"] == 400
    assert not cp.calls


def test_registered_merge_wait_schema_preserves_strict_fields():
    import importlib

    importlib.import_module("tools.kanban_tools")
    from tools.registry import registry

    schema = registry.get_schema("kanban_wait")
    assert schema is not None
    wait_schema = schema["parameters"]["properties"]["wait"]
    assert "github_pr_merged" in wait_schema["properties"]["kind"]["enum"]
    assert wait_schema["additionalProperties"] is False
    assert wait_schema["properties"]["pr_number"]["minimum"] == 1
    assert "git_ancestor" in wait_schema["properties"]["pr_number"]["description"]


@pytest.mark.parametrize("target", ["example/project#0", "example/project#no", "not-a-repo#42", "example/project#42@abc", "example/project#-1"])
def test_malformed_merge_target_rejected(target):
    cp = helpers._StrictContractCP()
    out = json.loads(ak.try_tool_dispatch("kanban_wait", {
        "wait": {"kind": "github_pr_merged", "target": target},
        "deadline_at": "2026-12-05T12:00:00Z",
    }, client=cp, env=helpers._leased_env()))
    assert out["ok"] is False
    assert out["status"] == 400
    assert not cp.calls
