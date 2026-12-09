"""Focused unit tests for first-class ``completion_outcome`` on ``kanban_complete``."""
from __future__ import annotations

import json
from typing import Any

import pytest
from tests._fixtures import kanban_sqlite as _kanban_oracles
local_kanban_oracle = _kanban_oracles.local_kanban_oracle

from tests._fixtures.kanban_sqlite import kanban_db as kb
from hermes_cli.aurora_kanban import AuroraKanbanClient, AuroraKanbanError
from hermes_cli.control_plane import ControlPlaneClient, ControlPlaneError, build_lease_complete_body
from hermes_cli import kanban_aurora_tools
from tools.kanban_tools_schemas import (
    COMPLETION_OUTCOME_VALUES,
    KANBAN_COMPLETE_SCHEMA,
    normalize_completion_outcome,
)


def _setup_local_task(tmp_path, monkeypatch, *, task_title: str = "QA check"):
    from hermes_cli import kanban_db_connect as kbc

    db_path = tmp_path / "kanban.db"
    monkeypatch.setenv("HERMES_KANBAN_DB", str(db_path))
    monkeypatch.delenv("HERMES_AURORA_CP_URL", raising=False)
    monkeypatch.delenv("HERMES_CONTROL_PLANE_URL", raising=False)
    monkeypatch.delenv("HERMES_AURORA_KANBAN", raising=False)
    monkeypatch.delenv("HERMES_KANBAN_TASK", raising=False)
    monkeypatch.delenv("HERMES_KANBAN_RUN_ID", raising=False)
    monkeypatch.delenv("HERMES_CONTROL_PLANE_CARD_ID", raising=False)
    monkeypatch.delenv("HERMES_CONTROL_PLANE_RUN_ID", raising=False)
    monkeypatch.delenv("HERMES_CONTROL_PLANE_LEASE_TOKEN", raising=False)

    kb._INITIALIZED_PATHS.clear()
    kb.init_db(db_path)
    conn = kbc.connect(db_path)
    try:
        tid = kb.create_task(conn, title=task_title, body="Verify behavior", assignee="worker")
    finally:
        conn.close()
    return db_path, tid


def test_normalize_completion_outcome():
    assert normalize_completion_outcome(None) is None
    assert normalize_completion_outcome("passed") == "passed"
    assert normalize_completion_outcome("  FAILED ") == "failed"
    assert normalize_completion_outcome("Partial") == "partial"
    assert normalize_completion_outcome("unverified") == "unverified"
    for bad in ("unknown", "", "   ", 123, True):
        with pytest.raises(ValueError, match="completion_outcome"):
            normalize_completion_outcome(bad)


def test_kanban_complete_schema_declares_completion_outcome():
    props = KANBAN_COMPLETE_SCHEMA["parameters"]["properties"]
    assert "completion_outcome" in props
    spec = props["completion_outcome"]
    assert spec["type"] == "string"
    assert spec["enum"] == ["passed", "failed", "partial", "unverified"]
    assert list(COMPLETION_OUTCOME_VALUES) == ["passed", "failed", "partial", "unverified"]
    assert "completion_outcome" not in KANBAN_COMPLETE_SCHEMA["parameters"]["required"]
    desc = spec["description"].lower()
    for word in ("passed", "failed", "partial", "unverified"):
        assert word in desc


@pytest.mark.parametrize(
    ("raw_outcome", "expected"),
    [
        ("passed", "passed"),
        ("failed", "failed"),
        ("  PARTIAL  ", "partial"),
        ("Unverified", "unverified"),
    ],
)
def test_handle_complete_valid_completion_outcome_stamps_metadata(
    tmp_path, monkeypatch, raw_outcome, expected
):
    import tools.kanban_tools
    from tools.registry import registry

    db_path, tid = _setup_local_task(tmp_path, monkeypatch)
    out = json.loads(
        registry.dispatch(
            "kanban_complete",
            {
                "task_id": tid,
                "summary": "QA run finished",
                "completion_outcome": raw_outcome,
                "metadata": {"checks": 3},
            },
        )
    )
    assert out.get("ok") is True
    from hermes_cli import kanban_db_connect as kbc
    conn = kbc.connect(db_path)
    try:
        task = kb.get_task(conn, tid)
        run = kb.latest_run(conn, tid)
    finally:
        conn.close()
    assert task is not None and task.status == "done"
    assert run is not None
    assert run.metadata["completion_outcome"] == expected
    assert run.metadata["checks"] == 3


def test_handle_complete_completion_outcome_creates_metadata_dict_when_omitted(tmp_path, monkeypatch):
    import tools.kanban_tools
    from tools.registry import registry

    db_path, tid = _setup_local_task(tmp_path, monkeypatch)
    out = json.loads(
        registry.dispatch(
            "kanban_complete",
            {
                "task_id": tid,
                "summary": "QA failed without extra metadata",
                "completion_outcome": "failed",
            },
        )
    )
    assert out.get("ok") is True
    from hermes_cli import kanban_db_connect as kbc
    conn = kbc.connect(db_path)
    try:
        run = kb.latest_run(conn, tid)
    finally:
        conn.close()
    assert run is not None
    assert run.metadata["completion_outcome"] == "failed"


@pytest.mark.parametrize("bad_outcome", ["invalid", "", "   ", 123, True])
def test_handle_complete_rejects_invalid_completion_outcome(tmp_path, monkeypatch, bad_outcome):
    import tools.kanban_tools
    from tools.registry import registry

    db_path, tid = _setup_local_task(tmp_path, monkeypatch)
    out = json.loads(
        registry.dispatch(
            "kanban_complete",
            {
                "task_id": tid,
                "summary": "Should fail validation",
                "completion_outcome": bad_outcome,
            },
        )
    )
    assert "error" in out
    assert "completion_outcome" in out["error"]
    from hermes_cli import kanban_db_connect as kbc
    conn = kbc.connect(db_path)
    try:
        task = kb.get_task(conn, tid)
    finally:
        conn.close()
    assert task is not None and task.status != "done"


class _FakeAuroraClient:
    def __init__(self, *, fail_first_422: bool = False):
        self.fail_first_422 = fail_first_422
        self.calls: list[dict[str, Any]] = []
        self.patches: list[dict[str, Any]] = []
        self._failed_once = False

    def get_card(self, card_id: str) -> dict[str, Any]:
        return {"id": card_id, "status": "running", "metadata": {}}

    def get_card_detail(self, card_id: str) -> dict[str, Any]:
        return {"card": self.get_card(card_id)}

    def patch_card(self, card_id: str, payload: dict[str, Any], *, actor: str = "") -> dict[str, Any]:
        self.patches.append({"card_id": card_id, "payload": dict(payload), "actor": actor})
        return {"id": card_id, "status": "running"}

    def lease_complete(
        self,
        run_id: str,
        lease_token: str,
        *,
        summary: str | None = None,
        result: str | None = None,
        next_status: str = "done",
        metadata: dict[str, Any] | None = None,
        session_id: str | None = None,
        completion: dict[str, Any] | None = None,
        exit_envelope: dict[str, Any] | None = None,
        completion_outcome: Any = None,
    ) -> dict[str, Any]:
        call = {
            "run_id": run_id,
            "lease_token": lease_token,
            "summary": summary,
            "result": result,
            "next_status": next_status,
            "metadata": metadata,
            "session_id": session_id,
            "completion": completion,
            "exit_envelope": exit_envelope,
            "completion_outcome": completion_outcome,
        }
        self.calls.append(call)
        if self.fail_first_422 and not self._failed_once and completion_outcome is not None:
            self._failed_once = True
            raise AuroraKanbanError(422, "HTTP 422: unknown field")
        return {"status": "done"}


def test_aurora_tool_complete_forwards_top_level_completion_outcome(monkeypatch):
    cli = _FakeAuroraClient()
    env = {
        "HERMES_CONTROL_PLANE_CARD_ID": "t_qa1",
        "HERMES_CONTROL_PLANE_RUN_ID": "run_123",
        "HERMES_CONTROL_PLANE_LEASE_TOKEN": "tok_abc",
    }
    res = json.loads(
        kanban_aurora_tools._tool_complete(
            {"summary": "Smoke test failed", "completion_outcome": " Failed "},
            cli=cli,
            tid="t_qa1",
            default_tid="t_qa1",
            actor="worker",
            env=env,
        )
    )
    assert res["ok"] is True
    assert len(cli.calls) == 1
    assert cli.calls[0]["completion_outcome"] == "failed"
    assert cli.calls[0]["metadata"]["completion_outcome"] == "failed"
    assert cli.patches[-1]["payload"]["metadata"]["completion"]["metadata"]["completion_outcome"] == "failed"


def test_aurora_tool_complete_extracts_outcome_from_metadata():
    cli = _FakeAuroraClient()
    env = {
        "HERMES_CONTROL_PLANE_CARD_ID": "t_qa2",
        "HERMES_CONTROL_PLANE_RUN_ID": "run_456",
        "HERMES_CONTROL_PLANE_LEASE_TOKEN": "tok_def",
    }
    res = json.loads(
        kanban_aurora_tools._tool_complete(
            {"summary": "Partial check", "metadata": {"completion_outcome": "partial"}},
            cli=cli,
            tid="t_qa2",
            default_tid="t_qa2",
            actor="worker",
            env=env,
        )
    )
    assert res["ok"] is True
    assert cli.calls[0]["completion_outcome"] == "partial"


def test_aurora_tool_complete_rejects_invalid_outcome():
    cli = _FakeAuroraClient()
    env = {
        "HERMES_CONTROL_PLANE_CARD_ID": "t_qa3",
        "HERMES_CONTROL_PLANE_RUN_ID": "run_789",
        "HERMES_CONTROL_PLANE_LEASE_TOKEN": "tok_ghi",
    }
    res = json.loads(
        kanban_aurora_tools._tool_complete(
            {"summary": "Bad outcome", "completion_outcome": "unknown"},
            cli=cli,
            tid="t_qa3",
            default_tid="t_qa3",
            actor="worker",
            env=env,
        )
    )
    assert "error" in res
    assert "completion_outcome" in res["error"]
    assert cli.calls == []


def test_aurora_lease_complete_propagates_422_loudly():
    cli = _FakeAuroraClient(fail_first_422=True)
    with pytest.raises(AuroraKanbanError) as exc_info:
        cli.lease_complete(
            "run_422",
            "tok_422",
            summary="No silent strip",
            result="No silent strip",
            next_status="done",
            metadata={"completion_outcome": "unverified"},
            session_id="sess_422",
            completion={"completion_outcome": "unverified"},
            exit_envelope={"status": "completed"},
            completion_outcome="unverified",
        )
    assert exc_info.value.status == 422
    assert len(cli.calls) == 1
    assert cli.calls[0]["completion_outcome"] == "unverified"
    assert cli.calls[0]["completion"] == {"completion_outcome": "unverified"}
    assert cli.calls[0]["exit_envelope"] == {"status": "completed"}
    assert cli.calls[0]["session_id"] == "sess_422"


def test_aurora_lease_complete_propagates_control_plane_422_loudly():
    class _FailingControlPlaneClient:
        def __init__(self) -> None:
            self.calls: list[dict[str, Any]] = []

        def get_card_detail(self, card_id: str) -> dict[str, Any]:
            return {"card": {"id": card_id, "status": "running", "metadata": {}}}

        def patch_card(self, card_id: str, payload: dict[str, Any], *, actor: str = "") -> dict[str, Any]:
            return {"card": {"id": card_id, "status": "running"}}

        def lease_complete(self, run_id: str, lease_token: str, **kwargs: Any) -> dict[str, Any]:
            self.calls.append({"run_id": run_id, "lease_token": lease_token, **kwargs})
            raise ControlPlaneError("HTTP 422: validation failed", status=422)

    cli = _FailingControlPlaneClient()
    with pytest.raises(ControlPlaneError) as exc_info:
        cli.lease_complete(
            "run_cp422",
            "tok_cp422",
            summary="Fail loud",
            result="Fail loud",
            next_status="done",
            metadata={"checks": 2},
            session_id="sess_cp",
            completion={"checks": 2},
            exit_envelope={"status": "completed"},
            completion_outcome="failed",
        )
    assert exc_info.value.status == 422
    assert len(cli.calls) == 1
    assert cli.calls[0]["completion_outcome"] == "failed"

    out = json.loads(
        kanban_aurora_tools.try_tool_dispatch(
            "kanban_complete",
            {"summary": "Fail loud", "completion_outcome": "failed"},
            client=cli,
            env={
                "HERMES_AURORA_KANBAN": "1",
                "HERMES_CONTROL_PLANE_CARD_ID": "t_cp422",
                "HERMES_CONTROL_PLANE_RUN_ID": "run_cp422",
                "HERMES_CONTROL_PLANE_LEASE_TOKEN": "tok_cp422",
            },
        )
        or "{}"
    )
    assert out["ok"] is False and out["status"] == 422


def test_aurora_and_control_plane_clients_forward_completion_outcome():
    ak_posted: list[dict[str, Any]] = []
    ak = AuroraKanbanClient("http://127.0.0.1:8780", api_token="t")
    ak._request = lambda method, path, body=None, **_kw: ak_posted.append({"method": method, "path": path, "body": body}) or {"ok": True}  # type: ignore[assignment]

    ak.lease_complete("r1", "tok1", summary="done", completion_outcome=" Failed ")
    ak.lease_complete("r2", "tok2", summary="done", metadata={"completion_outcome": "PARTIAL"})
    ak.lease_complete("r3", "tok3", summary="done", metadata={"checks": 2})

    assert ak_posted[0]["path"] == "/v1/leases/r1/complete"
    assert ak_posted[0]["body"]["completion_outcome"] == "failed"
    assert ak_posted[1]["body"]["completion_outcome"] == "partial"
    assert "completion_outcome" not in ak_posted[2]["body"]

    cp_posted: list[dict[str, Any]] = []
    cp = ControlPlaneClient("http://127.0.0.1:8780", token="t")
    cp.request = lambda method, path, body=None, **_kw: cp_posted.append({"method": method, "path": path, "body": body}) or {"ok": True}  # type: ignore[assignment]

    cp.lease_complete("r4", "tok4", summary="done", completion_outcome="unverified")
    cp.lease_complete("r5", "tok5", summary="done", metadata={"completion_outcome": "passed"})
    cp.lease_complete("r6", "tok6", summary="done", metadata={"checks": 2})

    assert cp_posted[0]["path"] == "/v1/leases/r4/complete"
    assert cp_posted[0]["body"]["completion_outcome"] == "unverified"
    assert cp_posted[1]["body"]["completion_outcome"] == "passed"
    assert "completion_outcome" not in cp_posted[2]["body"]

    assert build_lease_complete_body(
        "tok7",
        summary="done",
        metadata={"completion_outcome": "PARTIAL"},
    ) == {
        "lease_token": "tok7",
        "summary": "done",
        "next_status": "done",
        "metadata": {"completion_outcome": "PARTIAL"},
        "completion_outcome": "partial",
    }


def test_aurora_unleased_tool_complete_persists_completion_outcome():
    cli = _FakeAuroraClient()
    res = json.loads(
        kanban_aurora_tools._tool_complete(
            {"summary": "Unleased QA failure", "completion_outcome": "failed"},
            cli=cli,
            tid="t_unleased",
            default_tid="",
            actor="orchestrator",
            env={},
        )
    )
    assert res["ok"] is True
    assert cli.calls == []
    assert len(cli.patches) == 1
    patch_payload = cli.patches[0]["payload"]
    assert patch_payload["status"] == "done"
    assert patch_payload["result"] == "Unleased QA failure"
    assert patch_payload["metadata"] == {
        "completion_outcome": "failed",
        "completion_outcome_resolved": False,
    }
