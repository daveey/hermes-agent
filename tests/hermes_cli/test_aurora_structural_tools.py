"""Comprehensive tests for typed structural Kanban tools, structured wait validation, and reader contracts (v1)."""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Mapping
import uuid

import pytest

from agent import kanban_stop
from agent.transports.hermes_tools_mcp_server import EXPOSED_TOOLS
from hermes_cli import aurora_kanban as ak
from hermes_cli.run_exit_envelope import RUN_RESULT_FILE_ENV
from tools import toolsets as toolsets_mod
from tools.registry import registry

RUN_UUID = str(uuid.UUID("11111111-2222-4333-8444-555555555555"))
LEASE_UUID = str(uuid.UUID("aaaaaaaa-bbbb-4ccc-8ddd-eeeeeeeeeeee"))


class StructuralFakeCP(ak.AuroraKanbanClient):
    """In-memory Aurora Control Plane fake validating v1 structural endpoints and 404 fallbacks."""

    def __init__(
        self,
        *,
        support_holds: bool = True,
        support_waits: bool = True,
        reject_complete_v1: bool = False,
        unmet_dependencies: int = 1,
    ) -> None:
        super().__init__("http://127.0.0.1:8780", api_token="test-tok")
        self.support_holds = support_holds
        self.support_waits = support_waits
        self.reject_complete_v1 = reject_complete_v1
        self.unmet_dependencies = unmet_dependencies
        self.calls: list[tuple[str, str, dict[str, Any] | None]] = []
        self.cards: dict[str, dict[str, Any]] = {
            "t_card1": {
                "id": "t_card1",
                "title": "Implement structural tools",
                "status": "running",
                "version": 1,
                "lane": "default",
                "current_run_id": RUN_UUID,
                "owning_session_id": "sess-struct",
                "created_at": "2026-12-02T18:00:00Z",
                "updated_at": "2026-12-02T18:05:00Z",
                "metadata": {"aurora_native": True},
            }
        }

    def _request(
        self,
        method: str,
        path: str,
        *,
        query: Mapping[str, Any] | None = None,
        body: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        payload = dict(body) if body is not None else None
        self.calls.append((method, path, payload))

        if method == "GET" and path.startswith("/v1/cards/"):
            cid = path.rsplit("/", 1)[-1]
            return {"card": dict(self.cards[cid]), "runs": [], "comments": [], "dependencies": []}

        if method == "POST" and path.endswith("/holds"):
            if not self.support_holds:
                raise ak.AuroraKanbanError(404, "holds endpoint unavailable on older CP")
            cid = path.split("/")[3]
            card = self.cards[cid]
            card.update(
                status="blocked",
                red=True,
                block_kind="needs_input",
                blocking_question=payload["question"],
                blocking_choices=payload["choices"],
                blocked_at="2026-12-02T18:10:00Z",
                current_run_id=None,
                version=card["version"] + 1,
            )
            return {
                "hold": {"id": "hold-1", "kind": payload["kind"], "state": "active"},
                "ask": {"id": "ask-1", "ask_kind": payload["ask_kind"]},
                "card": dict(card),
            }

        if method == "POST" and path.endswith("/waits"):
            if not self.support_waits:
                raise ak.AuroraKanbanError(404, "waits endpoint unavailable on older CP")
            cid = path.split("/")[3]
            card = self.cards[cid]
            card.update(
                status="scheduled",
                current_run_id=None,
                version=card["version"] + 1,
            )
            card["metadata"]["scheduled_until"] = payload["wake_deadline_at"]
            return {
                "wait": {"id": "wait-1", "kind": payload["kind"], "state": "waiting"},
                "card": dict(card),
            }

        if method == "POST" and path.endswith("/schedule"):
            cid = path.split("/")[3]
            card = self.cards[cid]
            card.update(status="scheduled", current_run_id=None, version=card["version"] + 1)
            card["metadata"].update(payload.get("metadata") or {})
            if payload.get("scheduled_until"):
                card["metadata"]["scheduled_until"] = payload["scheduled_until"]
            return {"ok": True, "card": dict(card)}

        if method == "POST" and path.endswith("/dependencies"):
            cid = path.split("/")[3]
            card = self.cards[cid]
            card["unmet_dependencies"] = self.unmet_dependencies
            return {"card": dict(card)}

        if method == "POST" and path.startswith("/v1/leases/") and path.endswith("/block"):
            card = self.cards["t_card1"]
            card.update(
                status="blocked",
                block_kind=payload["block_kind"],
                blocking_question=payload["question"],
                blocking_choices=payload.get("choices") or [],
                blocked_at="2026-12-02T18:10:00Z",
                current_run_id=None,
                version=card["version"] + 1,
            )
            return {"ok": True, "card": dict(card)}

        if method == "POST" and path.startswith("/v1/leases/") and path.endswith("/release"):
            card = self.cards["t_card1"]
            card.update(status="ready", current_run_id=None, version=card["version"] + 1)
            return {"ok": True, "card": dict(card)}

        if method == "POST" and path.startswith("/v1/leases/") and path.endswith("/complete"):
            if self.reject_complete_v1 and ("completion" in (payload or {}) or "exit_envelope" in (payload or {})):
                raise ak.AuroraKanbanError(422, "extra fields not permitted on legacy CP")
            card = self.cards["t_card1"]
            card.update(status="done", result=payload["result"], current_run_id=None, version=card["version"] + 1)
            return {"ok": True, "card": dict(card)}

        if method == "PATCH" and path.startswith("/v1/cards/"):
            cid = path.split("/")[3]
            card = self.cards[cid]
            for k, v in (payload or {}).items():
                if k == "metadata" and isinstance(v, dict):
                    card["metadata"].update(v)
                elif k not in ("actor", "expected_version"):
                    card[k] = v
            card["version"] += 1
            return {"card": dict(card), "actionability_fence_version": 1}

        if method == "POST" and path.endswith("/comments"):
            return {"comment": {"id": 99}}

        raise AssertionError(f"Unhandled {method} {path}")


def _leased_env(result_file: Path | None = None) -> dict[str, str]:
    env = {
        "HERMES_AURORA_KANBAN": "1",
        "HERMES_AURORA_CP_URL": "http://127.0.0.1:8780",
        "HERMES_CONTROL_PLANE_CARD_ID": "t_card1",
        "HERMES_CONTROL_PLANE_RUN_ID": RUN_UUID,
        "HERMES_CONTROL_PLANE_LEASE_TOKEN": LEASE_UUID,
        "HERMES_SESSION_ID": "sess-struct",
    }
    if result_file is not None:
        env[RUN_RESULT_FILE_ENV] = str(result_file)
    return env


def test_structural_tool_schemas_registered_across_surfaces() -> None:
    import importlib

    importlib.import_module("tools.kanban_tools")

    for tool_name in ("kanban_ask_human", "kanban_wait", "kanban_depend_on"):
        sch = registry.get_schema(tool_name)
        assert sch is not None, f"{tool_name} schema missing from registry"
        assert sch["name"] == tool_name
        assert tool_name in toolsets_mod._HERMES_CORE_TOOLS
        assert tool_name in toolsets_mod.TOOLSETS["kanban"]["tools"]
        assert tool_name in EXPOSED_TOOLS
        assert kanban_stop.session_called_kanban_terminal([
            {"role": "assistant", "tool_calls": [{"function": {"name": tool_name, "arguments": "{}"}}]},
        ])

    block_desc = registry.get_schema("kanban_block")["description"]
    assert "kanban_ask_human" in block_desc
    assert "kanban_wait" in block_desc
    assert "kanban_depend_on" in block_desc

    sched_props = registry.get_schema("kanban_schedule")["parameters"]["properties"]
    assert "deadline_at" in sched_props
    assert "scheduled_until" in sched_props
    assert "wait" in sched_props


def test_kanban_ask_human_fenced_hold_choice_requirement_and_404_fallback(tmp_path: Path) -> None:
    res_file = tmp_path / "ask_result.json"
    cp = StructuralFakeCP(support_holds=True)
    args = {
        "ask_kind": "approval",
        "title": "Approve production migration",
        "situation": "Migration 015 tested on staging; ready for prod Aurora cluster.",
        "tried": "Verified backward compatibility and zero-downtime lock bounds.",
        "why_human": "Production schema cutover requires owner sign-off.",
        "if_skipped": "Cards continue using legacy metadata projection.",
        "recommended_choice_id": "ship",
        "unblock_effect": "Applies migration 015 and deploys control plane",
        "archive_effect": "Aborts rollout and closes card",
        "choices": [
            {
                "id": "ship",
                "label": "Approve rollout",
                "consequence": "Runs migration 015 (~2s, reversible)",
                "cost_estimate": "~$0",
                "choice_action": "release",
            },
            {
                "id": "hold",
                "label": "Hold for tomorrow",
                "consequence": "Keeps card parked",
                "choice_action": "keep_parked",
            },
        ],
        "context": {"cluster": "aurora-prod-west2"},
    }
    # Decision/approval without >=2 choices is rejected cleanly with 400
    missing_choices_out = json.loads(
        ak.try_tool_dispatch(
            "kanban_ask_human",
            {k: v for k, v in args.items() if k != "choices"},
            client=cp,
            env=_leased_env(),
        )
        or "{}"
    )
    assert missing_choices_out["ok"] is False
    assert missing_choices_out["status"] == 400
    assert missing_choices_out["code"] == "missing_choices"
    assert cp.calls == []

    out = json.loads(ak.try_tool_dispatch("kanban_ask_human", args, client=cp, env=_leased_env(res_file)) or "{}")
    assert out["ok"] is True
    hold_call = next((m, p, b) for m, p, b in cp.calls if p == "/v1/cards/t_card1/holds")
    assert hold_call[0] == "POST"
    body = hold_call[2]
    assert body["kind"] == "human_decision"
    assert body["expected_run_id"] == RUN_UUID
    assert body["lease_token"] == LEASE_UUID
    assert body["ask"]["ask_kind"] == "approval"
    assert body["choices"][0]["recommended"] is True
    assert json.loads(res_file.read_text(encoding="utf-8"))["exit_kind"] == "blocked"

    # Physical step maps to kind="human_physical_step" and falls back to /v1/leases/{run_id}/block on 404
    fb_file = tmp_path / "ask_fallback.json"
    cp_old = StructuralFakeCP(support_holds=False)
    out_fb = json.loads(
        ak.try_tool_dispatch(
            "kanban_ask_human",
            {k: v for k, v in {**args, "ask_kind": "physical_step"}.items() if k != "choices"},
            client=cp_old,
            env=_leased_env(fb_file),
        )
        or "{}"
    )
    assert out_fb["ok"] is True
    block_call = next((m, p, b) for m, p, b in cp_old.calls if p == f"/v1/leases/{RUN_UUID}/block")
    assert block_call[2]["lease_token"] == LEASE_UUID
    assert block_call[2]["human_request"]["ask_kind"] == "physical_step"
    assert json.loads(fb_file.read_text(encoding="utf-8"))["exit_kind"] == "blocked"


def test_worker_unstructured_kanban_block_rejected_in_favor_of_kanban_ask_human() -> None:
    cp = StructuralFakeCP()
    for bad_payload in (
        {"reason": "Should we deploy to staging or prod first?"},
        {"kind": "needs_input", "question": "Pick A or B", "choices": []},
        {"kind": "capability", "reason": "Need production token"},
        {
            "kind": "needs_input",
            "reason": "Missing choices",
            "human_request": {
                "situation": "PR ready",
                "tried": "Checked CI",
                "why_human": "Owner must choose",
            },
        },
    ):
        out = json.loads(ak.try_tool_dispatch("kanban_block", bad_payload, client=cp, env=_leased_env()) or "{}")
        assert out["ok"] is False
        assert out["code"] == "use_kanban_ask_human"
        assert "kanban_ask_human" in out["error"]
    assert cp.calls == []

    # Internal Repo Manager escalation (clear_authority='owning_session') succeeds
    rm_out = json.loads(
        ak.try_tool_dispatch(
            "kanban_block",
            {"reason": "Escalate conflict to owning session manager", "clear_authority": "owning_session"},
            client=cp,
            env=_leased_env(),
        )
        or "{}"
    )
    assert rm_out["ok"] is True
    block_call = next((m, p, b) for m, p, b in cp.calls if p == f"/v1/leases/{RUN_UUID}/block")
    assert block_call[2]["clear_authority"] == "owning_session"


def test_kanban_wait_fenced_zero_comment_spam_and_404_fallback(tmp_path: Path) -> None:
    res_file = tmp_path / "wait_result.json"
    cp = StructuralFakeCP(support_waits=True)
    out = json.loads(
        ak.try_tool_dispatch(
            "kanban_wait",
            {
                "wait": {
                    "kind": "github_pr_checks",
                    "repo": "softmax-universe/daveey-hermes",
                    "pr_number": 5040,
                    "git_sha": "abc1234",
                },
                "deadline_at": "2026-12-02T20:30:00-08:00",
                "check_every_seconds": 120,
                "note": "Waiting on required CI checks for PR #5040",
                "watch": True,
            },
            client=cp,
            env=_leased_env(res_file),
        )
        or "{}"
    )
    assert out["ok"] is True
    wait_call = next((m, p, b) for m, p, b in cp.calls if p == "/v1/cards/t_card1/waits")
    wbody = wait_call[2]
    assert wbody["kind"] == "github_pr_checks"
    assert wbody["expected_run_id"] == RUN_UUID
    assert wbody["lease_token"] == LEASE_UUID
    assert wbody["repo"] == "softmax-universe/daveey-hermes"
    assert wbody["pr_number"] == 5040
    assert wbody["predicate"]["watch"] is True
    assert not any(p.endswith("/comments") for _, p, _ in cp.calls)
    env_json = json.loads(res_file.read_text(encoding="utf-8"))
    assert env_json["exit_kind"] == "scheduled"
    assert env_json["retry_after_at"] == "2026-12-03T04:30:00+00:00"

    # Older CP returning 404 on /waits falls back cleanly to fenced /schedule
    cp_old = StructuralFakeCP(support_waits=False)
    out_fb = json.loads(
        ak.try_tool_dispatch(
            "kanban_wait",
            {
                "wait": {"kind": "card_state", "target_card_id": "t_prereq", "until_statuses": ["done"]},
                "deadline_at": "2026-12-03T00:00:00Z",
                "note": "Waiting on prerequisite card",
            },
            client=cp_old,
            env=_leased_env(),
        )
        or "{}"
    )
    assert out_fb["ok"] is True
    sched_call = next((m, p, b) for m, p, b in cp_old.calls if p == "/v1/cards/t_card1/schedule")
    assert sched_call[2]["expected_run_id"] == RUN_UUID
    assert sched_call[2]["wake_on_card"] == {"card_id": "t_prereq", "until_statuses": ["done"]}
    assert not any(p.endswith("/comments") for _, p, _ in cp_old.calls)


@pytest.mark.parametrize(
    "bad_args, expected_code",
    [
        ({"wait": {"kind": "ci"}, "deadline_at": "2026-12-03T00:00:00Z"}, "missing_wait_target"),
        ({"wait": {"kind": "deploy"}, "deadline_at": "2026-12-03T00:00:00Z"}, "missing_wait_target"),
        ({"wait": {"kind": "card"}, "deadline_at": "2026-12-03T00:00:00Z"}, "missing_wait_target"),
        (
            {
                "wait": {"kind": "timer"},
                "wake_check": "gh pr checks 42",
                "deadline_at": "2026-12-03T00:00:00Z",
            },
            "wake_check_requires_explicit_wait_target",
        ),
    ],
)
def test_strict_write_time_wait_validation_rejects_missing_target_with_400(
    bad_args: dict[str, Any], expected_code: str
) -> None:
    cp = StructuralFakeCP()
    out = json.loads(ak.try_tool_dispatch("kanban_wait", bad_args, client=cp, env=_leased_env()) or "{}")
    assert out["ok"] is False
    assert out["status"] == 400
    assert out["code"] == expected_code
    assert cp.calls == []

    # kanban_schedule with bare wake_check and no structured wait.kind+target is ALSO rejected with 400!
    out_sched = json.loads(
        ak.try_tool_dispatch(
            "kanban_schedule",
            {"wake_check": "gh pr checks 42", "reason": "Wait for CI"},
            client=cp,
            env=_leased_env(),
        )
        or "{}"
    )
    assert out_sched["ok"] is False
    assert out_sched["status"] == 400
    assert out_sched["code"] == "wake_check_requires_explicit_wait"


def test_bare_scheduled_until_defaults_to_clock_and_preserves_tz_offset(tmp_path: Path) -> None:
    res_file = tmp_path / "sched.json"
    cp = StructuralFakeCP()
    out = json.loads(
        ak.try_tool_dispatch(
            "kanban_schedule",
            {"reason": "Soak window SCHEDULED_UNTIL=2026-12-02T14:15:00-08:00"},
            client=cp,
            env=_leased_env(res_file),
        )
        or "{}"
    )
    assert out["ok"] is True
    sched_call = next((m, p, b) for m, p, b in cp.calls if p == "/v1/cards/t_card1/schedule")
    assert sched_call[2]["expected_run_id"] == RUN_UUID
    assert sched_call[2]["lease_token"] == LEASE_UUID
    assert sched_call[2]["scheduled_until"] == "2026-12-02T14:15:00-08:00"
    assert sched_call[2]["metadata"]["wait"] == {"kind": "clock"}
    assert not any(p.endswith("/comments") for _, p, _ in cp.calls)

    due, date_s, hhmm_s = ak._aurora_scheduled_until(
        {},
        {},
        "Soak window SCHEDULED_UNTIL=2026-12-02T14:15:00-08:00",
    )
    assert date_s == "2026-12-02"
    assert hhmm_s == "22:15"
    assert due is not None


def test_readers_never_regex_parse_wake_check() -> None:
    """Even when metadata.wake_check contains gh/ssh/wait-check commands, readers never infer CI/deploy/card/PR."""
    bare_probe_card = {
        "id": "t_opaque_probe",
        "title": "Opaque probe legacy row",
        "status": "scheduled",
        "lane": "default",
        "metadata": {
            "wake_check": (
                "gh pr checks 42 --repo softmax-universe/babybear && "
                "ssh ubuntu@hermes-hub 'git -C ~/.hermes/hermes-agent merge-base --is-ancestor a1b2c3d4 HEAD' && "
                "hermes kanban wait-check task t_other999 --until done"
            ),
            "schedule_reason": "Polling external state",
        },
    }
    assert ak._aurora_delivery_wait(bare_probe_card) is None
    panel_wait = ak._aurora_wait_for_panel(bare_probe_card)
    assert panel_wait is not None
    assert panel_wait["waiting_on"] == "Polling external state"
    assert "wait_kind" not in panel_wait
    assert "watching" not in panel_wait


def test_kanban_depend_on_links_and_releases_leased_run(tmp_path: Path) -> None:
    res_file = tmp_path / "dep.json"
    cp = StructuralFakeCP(unmet_dependencies=2)
    out = json.loads(
        ak.try_tool_dispatch(
            "kanban_depend_on",
            {"prerequisite_card_ids": ["t_pre_a", "t_pre_b"], "note": "Needs schema + worker PRs"},
            client=cp,
            env=_leased_env(res_file),
        )
        or "{}"
    )
    assert out["ok"] is True
    dep_calls = [(m, p, b) for m, p, b in cp.calls if p == "/v1/cards/t_card1/dependencies"]
    assert [b["child_id"] for _, _, b in dep_calls] == ["t_pre_a", "t_pre_b"]
    block_call = next((m, p, b) for m, p, b in cp.calls if p == f"/v1/leases/{RUN_UUID}/block")
    assert block_call[2]["block_kind"] == "dependency"
    assert json.loads(res_file.read_text(encoding="utf-8"))["exit_kind"] == "scheduled"


def test_tool_complete_passes_completion_and_exit_envelope_and_fails_loud_on_422(tmp_path: Path) -> None:
    res_file = tmp_path / "comp.json"
    cp = StructuralFakeCP()
    md = {"verdict": "approve", "reviewed_sha": "abc123"}
    out = json.loads(
        ak.try_tool_dispatch(
            "kanban_complete",
            {"summary": "All checks green", "metadata": md},
            client=cp,
            env=_leased_env(res_file),
        )
        or "{}"
    )
    assert out["ok"] is True
    comp_call = next((m, p, b) for m, p, b in cp.calls if p == f"/v1/leases/{RUN_UUID}/complete")
    assert comp_call[2]["completion"] == md
    assert comp_call[2]["exit_envelope"]["exit_kind"] == "completed"
    assert json.loads(res_file.read_text(encoding="utf-8"))["completion"] == md

    # HTTP 422 on /complete fails loud instead of silently retrying with stripped fields
    cp_legacy = StructuralFakeCP(reject_complete_v1=True)
    out_leg = json.loads(
        ak.try_tool_dispatch(
            "kanban_complete",
            {"summary": "All checks green", "metadata": md},
            client=cp_legacy,
            env=_leased_env(),
        )
        or "{}"
    )
    assert "error" in out_leg
    assert "extra fields not permitted" in out_leg["error"]
    legacy_comp_calls = [b for _, p, b in cp_legacy.calls if p == f"/v1/leases/{RUN_UUID}/complete"]
    assert len(legacy_comp_calls) == 1
    assert legacy_comp_calls[0]["completion"] == md
    assert legacy_comp_calls[0]["exit_envelope"]["exit_kind"] == "completed"


def test_sqlite_fallback_structural_tools(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """When Aurora is disabled, SQLite fallback handlers use supported kanban_db APIs cleanly."""
    from hermes_cli import control_plane, kanban_db as kb, kanban_db_connect as kbc
    import importlib

    importlib.import_module("tools.kanban_tools")
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("HERMES_KANBAN_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("HERMES_AURORA_KANBAN", "0")
    monkeypatch.delenv("HERMES_CONTROL_PLANE_URL", raising=False)
    monkeypatch.delenv("HERMES_AURORA_CP_URL", raising=False)
    monkeypatch.setattr(control_plane, "_section", lambda config: {})

    conn = kbc.connect()
    try:
        prereq = kb.create_task(conn, title="Prereq", assignee="worker")
        t_ask = kb.create_task(conn, title="Ask task", assignee="worker")
        t_wait = kb.create_task(conn, title="Wait task", assignee="worker")
        t_dep = kb.create_task(conn, title="Dep task", assignee="worker")
    finally:
        conn.close()

    ask_res = json.loads(
        registry.dispatch(
            "kanban_ask_human",
            {
                "task_id": t_ask,
                "ask_kind": "decision",
                "title": "Pick region",
                "situation": "Both us-west-2 and us-east-1 available.",
                "tried": "Checked latency from hub.",
                "why_human": "Region choice affects billing.",
                "choices": [
                    {"id": "usw2", "label": "us-west-2", "consequence": "Co-located with hub"},
                    {"id": "use1", "label": "us-east-1", "consequence": "Closer to east-coast users"},
                ],
            },
        )
    )
    assert ask_res["ok"] is True and ask_res["status"] == "blocked"

    wait_res = json.loads(
        registry.dispatch(
            "kanban_wait",
            {
                "task_id": t_wait,
                "wait": {"kind": "ci", "target": "softmax-universe/daveey-hermes#5075"},
                "deadline_at": "2026-12-03T12:00:00Z",
                "note": "Wait on PR checks",
            },
        )
    )
    assert wait_res["ok"] is True and wait_res["status"] == "scheduled"

    dep_res = json.loads(
        registry.dispatch(
            "kanban_depend_on",
            {
                "task_id": t_dep,
                "prerequisite_card_ids": [prereq],
                "note": "Wait for prereq",
            },
        )
    )
    assert dep_res["ok"] is True and dep_res["prerequisite_card_ids"] == [prereq]

    conn = kbc.connect()
    try:
        t_sched = kb.create_task(conn, title="Sched task", assignee="worker")
    finally:
        conn.close()
    sched_res = json.loads(
        registry.dispatch(
            "kanban_schedule",
            {
                "task_id": t_sched,
                "deadline_at": "2026-12-03T18:00:00Z",
                "wait": {"kind": "clock"},
                "reason": "Soak window",
            },
        )
    )
    assert sched_res["ok"] is True
    assert "SCHEDULED_UNTIL=2026-12-03T18:00:00Z" in sched_res["reason"]


def test_structural_tools_redact_secrets_before_aurora_and_envelope_writes(tmp_path: Path) -> None:
    secret_pat = "ghp_1234567890abcdefghijklmnopqrstuvwxyz"
    secret_key = "sk-proj-secret1234567890abcdefghijkl"
    ask_file = tmp_path / "ask_redacted.json"
    cp = StructuralFakeCP(support_holds=True)
    out_ask = json.loads(
        ak.try_tool_dispatch(
            "kanban_ask_human",
            {
                "ask_kind": "decision",
                "title": f"Rotate token {secret_pat}",
                "situation": f"Header carried {secret_pat}",
                "tried": f"Tested {secret_key}",
                "why_human": f"Owner rotates {secret_pat}",
                "choices": [
                    {"id": "rot", "label": f"Rotate {secret_pat}", "consequence": f"Revokes {secret_key}"},
                    {"id": "keep", "label": "Defer", "consequence": "Leaves current auth"},
                ],
                "context": {"api_key": secret_key, "auth_header": f"Bearer {secret_pat}"},
            },
            client=cp,
            env=_leased_env(ask_file),
        )
        or "{}"
    )
    assert out_ask["ok"] is True
    serialized_calls = json.dumps(cp.calls)
    assert secret_pat not in serialized_calls
    assert secret_key not in serialized_calls
    assert secret_pat not in ask_file.read_text(encoding="utf-8")

    wait_file = tmp_path / "wait_redacted.json"
    cp_wait = StructuralFakeCP(support_waits=True)
    probe_cmd = "gh pr checks 5090 --repo Softmax-Universe/daveey-hermes"
    out_wait = json.loads(
        ak.try_tool_dispatch(
            "kanban_wait",
            {
                "wait": {
                    "kind": "named_probe",
                    "probe_name": "ci_gate",
                    "args": {"token": secret_pat},
                },
                "wake_check": probe_cmd,
                "deadline_at": "2026-12-03T12:00:00Z",
                "note": f"Polling with {secret_key}",
            },
            client=cp_wait,
            env=_leased_env(wait_file),
        )
        or "{}"
    )
    assert out_wait["ok"] is True
    wait_calls_s = json.dumps(cp_wait.calls)
    assert secret_pat not in wait_calls_s
    assert secret_key not in wait_calls_s
    assert secret_key not in wait_file.read_text(encoding="utf-8")
    wait_body = next(b for _m, p, b in cp_wait.calls if p == "/v1/cards/t_card1/waits")
    assert wait_body["wake_check"] == probe_cmd


def test_depend_on_stale_lease_precheck_and_domain_404_not_swallowed() -> None:
    # 1. Reclaimed/stale worker calling kanban_depend_on fails closed with 409 BEFORE mutating dependencies
    cp_stale = StructuralFakeCP()
    cp_stale.cards["t_card1"]["current_run_id"] = str(uuid.uuid4())
    out_stale = json.loads(
        ak.try_tool_dispatch(
            "kanban_depend_on",
            {"prerequisite_card_ids": ["t_pre_1"]},
            client=cp_stale,
            env=_leased_env(),
        )
        or "{}"
    )
    assert out_stale["ok"] is False
    assert out_stale["status"] == 409
    assert out_stale["code"] == "stale_lease_token"
    assert not any(p.endswith("/dependencies") for _m, p, _b in cp_stale.calls)

    # 2. Domain 404 ("Target card t_missing not found") on /waits is NOT swallowed into a /schedule fallback
    class Domain404CP(StructuralFakeCP):
        def _request(self, method: str, path: str, *, query: Any = None, body: Any = None) -> dict[str, Any]:
            self.calls.append((method, path, dict(body) if body is not None else None))
            if path.endswith("/waits"):
                raise ak.AuroraKanbanError(
                    404,
                    "HTTP 404 POST /waits",
                    detail={"detail": "Target card t_missing not found"},
                )
            if path.endswith("/holds"):
                raise ak.AuroraKanbanError(
                    404,
                    "HTTP 404 POST /holds",
                    detail={"detail": "Card t_card1 not found"},
                )
            return super()._request(method, path, query=query, body=body)

    cp_dom = Domain404CP()
    wait_404 = json.loads(
        ak.try_tool_dispatch(
            "kanban_wait",
            {
                "wait": {"kind": "card_state", "target_card_id": "t_missing", "until_statuses": ["done"]},
                "deadline_at": "2026-12-03T12:00:00Z",
            },
            client=cp_dom,
            env=_leased_env(),
        )
        or "{}"
    )
    assert wait_404["ok"] is False and wait_404["status"] == 404
    assert [p for _m, p, _b in cp_dom.calls] == ["/v1/cards/t_card1/waits"]

    cp_dom.calls.clear()
    hold_404 = json.loads(
        ak.try_tool_dispatch(
            "kanban_ask_human",
            {
                "ask_kind": "physical_step",
                "title": "Plug in device",
                "situation": "No USB target",
                "tried": "Checked lsusb",
                "why_human": "Physical cable required",
            },
            client=cp_dom,
            env=_leased_env(),
        )
        or "{}"
    )
    assert hold_404["ok"] is False and hold_404["status"] == 404
    assert [p for _m, p, _b in cp_dom.calls] == ["/v1/cards/t_card1/holds"]
