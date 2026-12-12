"""Comprehensive tests for typed structural Kanban tools, structured wait validation, and reader contracts (v1)."""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Mapping
import uuid

import pytest
from tests._fixtures import kanban_sqlite as _kanban_oracles
@pytest.fixture
def local_kanban_oracle(monkeypatch):
    _kanban_oracles.install(monkeypatch)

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

    def _handle_waits(self, cid: str, payload: dict[str, Any]) -> dict[str, Any]:
        if not self.support_waits:
            raise ak.AuroraKanbanError(404, "waits endpoint unavailable on older CP")
        card = self.cards[cid]
        card.update(status="scheduled", current_run_id=None, version=card["version"] + 1)
        waits_list = [
            {**w, "state": "cancelled", "cancel_reason": "replaced"}
            if payload.get("replace_existing") and w.get("state") == "waiting"
            else dict(w)
            for w in (card.get("waits") or [])
        ]
        new_wait = {
            "id": f"wait-{len(waits_list) + 1}",
            "kind": payload["kind"],
            "state": "waiting",
            "target": payload.get("target"),
            "wake_deadline_at": payload.get("wake_deadline_at"),
            "predicate": dict(payload.get("predicate") or {}),
        }
        for k in ("repo", "pr_number", "git_sha", "gh_run_id", "target_card_id", "probe_name", "note"):
            if k in payload:
                new_wait[k] = payload[k]
        waits_list.append(new_wait)
        card["waits"] = waits_list
        if payload.get("watch") is not None:
            card["metadata"]["watch"] = bool(payload["watch"])
        if isinstance(new_wait["predicate"].get("clock_only"), bool):
            card["metadata"]["clock_only"] = new_wait["predicate"]["clock_only"]
        waiting_deadlines = [w["wake_deadline_at"] for w in waits_list if w.get("state") == "waiting" and w.get("wake_deadline_at")]
        if waiting_deadlines:
            card["metadata"]["scheduled_until"] = min(waiting_deadlines)
        return {"wait": dict(new_wait), "card": dict(card)}

    def _handle_schedule(self, cid: str, payload: dict[str, Any]) -> dict[str, Any]:
        card = self.cards[cid]
        card.update(status="scheduled", current_run_id=None, version=card["version"] + 1)
        card["metadata"].update(payload.get("metadata") or {})
        if payload.get("scheduled_until"):
            card["metadata"]["scheduled_until"] = payload["scheduled_until"]
        existing_waits = [
            {**w, "state": "cancelled", "cancel_reason": "rescheduled"}
            if w.get("state") == "waiting"
            else dict(w)
            for w in (card.get("waits") or [])
        ]
        if isinstance(payload.get("wait"), Mapping):
            w_in = payload["wait"]
            new_wait = {
                "id": f"wait-{len(existing_waits) + 1}",
                "kind": w_in["kind"],
                "state": "waiting",
                "target": w_in.get("target"),
                "wake_deadline_at": w_in.get("wake_deadline_at") or payload.get("scheduled_until"),
                "predicate": dict(w_in.get("predicate") or {}),
            }
            for k in ("repo", "pr_number", "git_sha", "gh_run_id", "target_card_id", "probe_name", "note"):
                if k in w_in:
                    new_wait[k] = w_in[k]
            existing_waits.append(new_wait)
        card["waits"] = existing_waits
        return {"ok": True, "card": dict(card)}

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
                "ask": {"id": "ask-1", "ask_kind": (payload.get("ask") or {}).get("ask_kind")},
                "card": dict(card),
            }

        if method == "POST" and path.endswith("/waits"):
            return self._handle_waits(path.split("/")[3], payload or {})

        if method == "POST" and path.endswith("/schedule"):
            return self._handle_schedule(path.split("/")[3], payload or {})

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

    block_schema = registry.get_schema("kanban_block")
    block_desc = block_schema["description"]
    assert "kanban_ask_human" in block_desc
    assert "kanban_wait" in block_desc
    assert "kanban_depend_on" in block_desc
    assert block_schema["parameters"]["properties"]["kind"]["enum"] == ["transient", "capability"]

    assert registry.get_schema("kanban_schedule") is None
    assert "kanban_schedule" not in kanban_stop._TERMINAL_KANBAN_TOOLS
    assert "kanban_schedule" not in EXPOSED_TOOLS

    cont_props = set(registry.get_schema("kanban_continue")["parameters"]["properties"])
    assert cont_props == {"task_id", "checkpoint", "metadata", "board"}

    wait_props = set(registry.get_schema("kanban_wait")["parameters"]["properties"])
    assert {"watch", "replace_existing"} <= wait_props


def test_kanban_ask_human_requires_valid_top_level_human_authority_reason() -> None:
    cp = StructuralFakeCP(support_holds=True)
    base = {
        "ask_kind": "free_text",
        "title": "Need owner",
        "situation": "s",
        "tried": "t",
        "why_human": "w",
    }
    for bad in (None, "", "invented", "physical_action"):
        args = dict(base) if bad is None else {**base, "human_authority_reason": bad}
        out = json.loads(ak.try_tool_dispatch("kanban_ask_human", args, client=cp, env=_leased_env()) or "{}")
        assert out["ok"] is False
        assert out["status"] == 400
        assert out["code"] == "missing_human_authority_reason"
    assert cp.calls == []


def test_kanban_ask_human_fenced_hold_choice_requirement_and_clean_payload(tmp_path: Path) -> None:
    res_file = tmp_path / "ask_result.json"
    cp = StructuralFakeCP(support_holds=True)
    args = {
        "ask_kind": "approval",
        "title": "Approve production migration",
        "situation": "Migration 015 tested on staging; ready for prod Aurora cluster.",
        "tried": "Verified backward compatibility and zero-downtime lock bounds.",
        "why_human": "Production schema cutover requires owner sign-off.",
        "human_authority_reason": "security_boundary_approval",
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
    assert body["human_authority_reason"] == "security_boundary_approval"
    assert body["ask"]["ask_kind"] == "approval"
    assert body["ask"]["title"] == "Approve production migration"
    assert body["ask"]["situation"] == args["situation"]
    assert body["ask"]["tried"] == args["tried"]
    assert body["ask"]["why_human"] == args["why_human"]
    assert body["ask"]["context"] == args["context"]
    assert body["choices"][0]["recommended"] is True
    # No legacy details.human_request or duplicated top-level ask fields
    assert "details" not in body
    for dup_key in (
        "ask_kind", "title", "situation", "tried", "why_human",
        "context", "if_skipped", "recommended_choice_id", "unblock_effect", "archive_effect",
    ):
        assert dup_key not in body, f"Unexpected duplicated top-level key {dup_key!r} on /holds payload"
    assert json.loads(res_file.read_text(encoding="utf-8"))["exit_kind"] == "blocked"

    # Physical step maps to kind="human_physical_step"
    cp.calls.clear()
    cp.cards["t_card1"].update(status="running", current_run_id=RUN_UUID)
    phys_out = json.loads(
        ak.try_tool_dispatch(
            "kanban_ask_human",
            {k: v for k, v in {**args, "ask_kind": "physical_step"}.items() if k != "choices"},
            client=cp,
            env=_leased_env(tmp_path / "ask_phys.json"),
        )
        or "{}"
    )
    assert phys_out["ok"] is True
    phys_call = next((m, p, b) for m, p, b in cp.calls if p == "/v1/cards/t_card1/holds")
    assert phys_call[2]["kind"] == "human_physical_step"

    # 404 on /v1/cards/{tid}/holds fails cleanly with zero fallback to /leases/{run_id}/block
    cp_old = StructuralFakeCP(support_holds=False)
    out_404 = json.loads(
        ak.try_tool_dispatch(
            "kanban_ask_human",
            {k: v for k, v in {**args, "ask_kind": "physical_step"}.items() if k != "choices"},
            client=cp_old,
            env=_leased_env(),
        )
        or "{}"
    )
    assert out_404["ok"] is False and out_404["status"] == 404
    assert [p for _m, p, _b in cp_old.calls] == ["/v1/cards/t_card1/holds"]
    assert not any(p.endswith("/block") for _, p, _ in cp_old.calls)


def test_worker_unstructured_kanban_block_rejected_in_favor_of_kanban_ask_human() -> None:
    cp = StructuralFakeCP()
    for bad_payload in (
        {"reason": "Should we deploy to staging or prod first?"},
        {"kind": "needs_input", "reason": "Pick A or B"},
        {"kind": "capability", "reason": "Need production token"},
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

    # 404 on /v1/cards/{tid}/waits raises cleanly without silently falling back to /schedule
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
    assert out_fb["ok"] is False
    assert out_fb["status"] == 404
    assert [p for _m, p, _b in cp_old.calls] == ["/v1/cards/t_card1/waits"]
    assert not any(p.endswith("/schedule") for _, p, _ in cp_old.calls)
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
    bad_args: dict[str, Any], expected_code: str, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    from argparse import Namespace
    from hermes_cli import aurora_kanban_dispatch as akd

    cp = StructuralFakeCP()
    out = json.loads(ak.try_tool_dispatch("kanban_wait", bad_args, client=cp, env=_leased_env()) or "{}")
    assert out["ok"] is False
    assert out["status"] == 400
    assert out["code"] == expected_code
    assert cp.calls == []

    # CLI schedule with bare wake_check and no structured wait.kind+target is ALSO rejected
    monkeypatch.setenv("HERMES_AURORA_KANBAN", "1")
    monkeypatch.setenv("HERMES_AURORA_CP_URL", "http://127.0.0.1:8780")
    rc = akd.try_cli_dispatch(
        "schedule",
        Namespace(task_id="t_card1", wake_check="gh pr checks 42", reason="Wait for CI", json=False),
        client=cp,
    )
    assert rc == 2
    assert "wake_check requires explicit wait.kind" in capsys.readouterr().err


def test_bare_scheduled_until_defaults_to_clock_and_preserves_tz_offset(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from argparse import Namespace
    from hermes_cli import aurora_kanban_dispatch as akd

    monkeypatch.setenv("HERMES_AURORA_KANBAN", "1")
    monkeypatch.setenv("HERMES_AURORA_CP_URL", "http://127.0.0.1:8780")
    cp = StructuralFakeCP()
    rc = akd.try_cli_dispatch(
        "schedule",
        Namespace(task_id="t_card1", reason="Soak window SCHEDULED_UNTIL=2026-12-02T14:15:00-08:00", json=False),
        client=cp,
    )
    assert rc == 0
    wait_call = next((m, p, b) for m, p, b in cp.calls if p == "/v1/cards/t_card1/waits")
    assert wait_call[2]["wake_deadline_at"] == "2026-12-02T14:15:00-08:00"
    assert wait_call[2]["kind"] == "clock"
    assert wait_call[2]["replace_existing"] is True
    assert not any(p.endswith("/schedule") for _, p, _ in cp.calls)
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
    # Leased builder/worker runs are fenced from mutating the DAG; DAG-capable roles (e.g. promoter) link & release.
    denied = json.loads(
        ak.try_tool_dispatch(
            "kanban_depend_on",
            {"prerequisite_card_ids": ["t_pre_a"], "note": "Builder attempt"},
            client=cp,
            env=_leased_env(res_file),
        )
        or "{}"
    )
    assert denied["ok"] is False and denied["code"] == "worker_cannot_mutate_dag"
    assert cp.calls == []

    out = json.loads(
        ak.try_tool_dispatch(
            "kanban_depend_on",
            {"prerequisite_card_ids": ["t_pre_a", "t_pre_b"], "note": "Needs schema + worker PRs"},
            client=cp,
            env={**_leased_env(res_file), "HERMES_WORKER_CARD_ROLE": "promoter"},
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


@pytest.mark.usefixtures("local_kanban_oracle")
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
                "human_authority_reason": "security_boundary_approval",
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
                "human_authority_reason": "security_boundary_approval",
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
            env={**_leased_env(), "HERMES_WORKER_CARD_ROLE": "promoter"},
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
                "human_authority_reason": "security_boundary_approval",
            },
            client=cp_dom,
            env=_leased_env(),
        )
        or "{}"
    )
    assert hold_404["ok"] is False and hold_404["status"] == 404
    assert [p for _m, p, _b in cp_dom.calls] == ["/v1/cards/t_card1/holds"]


@pytest.mark.parametrize(
    "ephemeral_cmd",
    [
        "python3 /tmp/hermes-work/8f3a1b2c-1111-4222-8333-444455556666/work/wake.py",
        "grep -q MERGED /Users/daveey/Library/Caches/hermes-worker/work/8f3a1b2c-1111/work/land.log",
        "bash /home/ubuntu/.hermes/kanban/workspaces/t_card1/probe.sh",
        "python3 ~/.hermes/kanban/workspaces/t_card1/check_ci.py",
        "python3 $HERMES_WORKER_WORK_ROOT/run1/wake.py",
    ],
)
def test_ephemeral_worker_scratch_wake_check_rejected_across_tools_and_cli(
    ephemeral_cmd: str,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from argparse import Namespace
    from hermes_cli import aurora_kanban_dispatch as akd

    cp = StructuralFakeCP()
    env = _leased_env()

    out_wait = json.loads(
        ak.try_tool_dispatch(
            "kanban_wait",
            {
                "wait": {"kind": "merge_queue", "target": "softmax-universe/babybear#1513"},
                "wake_check": ephemeral_cmd,
                "deadline_at": "2026-12-03T12:00:00Z",
            },
            client=cp,
            env=env,
        )
        or "{}"
    )
    assert out_wait["ok"] is False
    assert out_wait["status"] == 400
    assert out_wait["code"] == "ephemeral_wake_check_path"
    assert "hermes-hub" in out_wait["error"]
    assert "merge_queue" in out_wait["error"]
    assert cp.calls == []

    monkeypatch.setenv("HERMES_AURORA_KANBAN", "1")
    monkeypatch.setenv("HERMES_AURORA_CP_URL", "http://127.0.0.1:8780")
    cli_args = Namespace(
        task_id="t_card1",
        reason=["Wait", "for", "PR"],
        wake_check=ephemeral_cmd,
        wait="merge_queue:softmax-universe/babybear#1513",
        until="2026-12-03T12:00:00Z",
        json=False,
    )
    rc = akd.try_cli_dispatch("schedule", cli_args, client=cp)
    captured = capsys.readouterr()
    assert rc == 2
    assert "ephemeral_wake_check_path" in captured.err
    assert cp.calls == []


def test_reject_ephemeral_wake_check_honors_custom_worker_work_root() -> None:
    from hermes_cli.aurora_structural import reject_ephemeral_wake_check

    cp = StructuralFakeCP()
    custom_env = {**_leased_env(), "HERMES_WORKER_WORK_ROOT": "/var/lib/hermes-worker/custom-work"}
    out = json.loads(
        ak.try_tool_dispatch(
            "kanban_wait",
            {
                "wait": {"kind": "github_pr_checks", "target": "softmax-universe/babybear#1513"},
                "wake_check": "python3 /var/lib/hermes-worker/custom-work/run-99/wake.py",
                "deadline_at": "2026-12-03T12:00:00Z",
            },
            client=cp,
            env=custom_env,
        )
        or "{}"
    )
    assert out["ok"] is False
    assert out["code"] == "ephemeral_wake_check_path"
    assert cp.calls == []

    # Generic /tmp in HERMES_WORKER_WORK_ROOT must NOT reject unrelated self-contained commands.
    reject_ephemeral_wake_check("test -f /tmp/persistent-probe-ok", env={"HERMES_WORKER_WORK_ROOT": "/tmp"})


def test_normalize_and_validate_wait_populates_structured_github_targets() -> None:
    from hermes_cli.aurora_structural import normalize_and_validate_wait

    mq_shorthand = normalize_and_validate_wait(
        raw_wait={"kind": "merge_queue", "target": "owner/repo#123@deadbeef"}
    )
    assert mq_shorthand == {
        "kind": "merge_queue",
        "repo": "owner/repo",
        "pr_number": 123,
        "git_sha": "deadbeef",
        "target": "owner/repo#123@deadbeef",
    }

    mq_url = normalize_and_validate_wait(
        raw_wait={"kind": "merge_queue", "target": "https://github.com/owner/repo/pull/123"}
    )
    assert mq_url == {
        "kind": "merge_queue",
        "repo": "owner/repo",
        "pr_number": 123,
        "target": "https://github.com/owner/repo/pull/123",
    }

    pr_checks_url = normalize_and_validate_wait(
        raw_wait={"kind": "github_pr_checks", "target": "https://github.com/owner/repo/pull/123/commits/abc1234"}
    )
    assert pr_checks_url == {
        "kind": "github_pr_checks",
        "repo": "owner/repo",
        "pr_number": 123,
        "git_sha": "abc1234",
        "target": "https://github.com/owner/repo/pull/123/commits/abc1234",
    }

    pr_checks_short = normalize_and_validate_wait(
        raw_wait={"kind": "github_pr_checks", "target": "owner/repo#123@sha999"}
    )
    assert pr_checks_short == {
        "kind": "github_pr_checks",
        "repo": "owner/repo",
        "pr_number": 123,
        "git_sha": "sha999",
        "target": "owner/repo#123@sha999",
    }

    gh_run_url = normalize_and_validate_wait(
        raw_wait={"kind": "github_run", "target": "https://github.com/owner/repo/actions/runs/456"}
    )
    assert gh_run_url == {
        "kind": "github_run",
        "repo": "owner/repo",
        "gh_run_id": 456,
        "target": "https://github.com/owner/repo/actions/runs/456",
    }

    ci_pr_url = normalize_and_validate_wait(
        raw_wait={"kind": "ci", "target": "https://github.com/owner/repo/pull/123@cafebabe"}
    )
    assert ci_pr_url == {
        "kind": "ci",
        "repo": "owner/repo",
        "pr_number": 123,
        "git_sha": "cafebabe",
        "target": "https://github.com/owner/repo/pull/123@cafebabe",
    }

    ci_run_url = normalize_and_validate_wait(
        raw_wait={"kind": "ci", "target": "https://github.com/owner/repo/actions/runs/456"}
    )
    assert ci_run_url == {
        "kind": "ci",
        "repo": "owner/repo",
        "gh_run_id": 456,
        "target": "https://github.com/owner/repo/actions/runs/456",
    }

    deploy_sha = normalize_and_validate_wait(
        raw_wait={"kind": "deploy", "target": "owner/repo#123@feedface"}
    )
    assert deploy_sha == {
        "kind": "deploy",
        "repo": "owner/repo",
        "git_sha": "feedface",
        "target": "owner/repo#123@feedface",
    }
    assert "pr_number" not in deploy_sha and "gh_run_id" not in deploy_sha


@pytest.mark.usefixtures("local_kanban_oracle")
def test_sqlite_cli_and_tools_reject_ephemeral_wake_check(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    import importlib
    from hermes_cli import control_plane, kanban as kanban_cli, kanban_db as kb, kanban_db_connect as kbc

    importlib.import_module("tools.kanban_tools")
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("HERMES_KANBAN_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("HERMES_AURORA_KANBAN", "0")
    monkeypatch.delenv("HERMES_CONTROL_PLANE_URL", raising=False)
    monkeypatch.delenv("HERMES_AURORA_CP_URL", raising=False)
    monkeypatch.setattr(control_plane, "_section", lambda config: {})

    conn = kbc.connect()
    try:
        tid = kb.create_task(conn, title="SQLite task", assignee="worker")
    finally:
        conn.close()

    wait_err = json.loads(
        registry.dispatch(
            "kanban_wait",
            {
                "task_id": tid,
                "wait": {"kind": "merge_queue", "target": "owner/repo#123"},
                "wake_check": "python3 /tmp/hermes-work/run1/wake.py",
                "deadline_at": "2026-12-03T12:00:00Z",
            },
        )
    )
    assert wait_err["code"] == "ephemeral_wake_check_path"

    slash_out = kanban_cli.run_slash(
        f"schedule {tid} --wake-check 'python3 /tmp/hermes-work/run1/wake.py' --wait merge_queue:owner/repo#123"
    )
    assert "ephemeral_wake_check_path" in slash_out


def _assert_cp_create_wait_payload_compatible(wait_dict: Mapping[str, Any]) -> None:
    """Verify ``CreateWaitPayload`` conforms to Aurora CP ``ConfigDict(extra='forbid')``."""
    from hermes_cli.aurora_structural import CP_WAITS_ENDPOINT_KINDS, _CP_WAIT_KIND_FIELDS

    base_keys = {
        "kind",
        "expected_run_id",
        "lease_token",
        "target",
        "wake_deadline_at",
        "scheduled_until",
        "wake_check",
        "wake_every_seconds",
        "predicate",
        "note",
        "watch",
        "replace_existing",
        "actor",
        "session_id",
    }
    kind = wait_dict["kind"]
    assert kind in CP_WAITS_ENDPOINT_KINDS, f"Unsupported CP wait kind: {kind!r}"
    allowed_keys = base_keys | set(_CP_WAIT_KIND_FIELDS[kind])
    extra = set(wait_dict.keys()) - allowed_keys
    assert not extra, f"Forbidden extra keys on CreateWaitPayload({kind!r}): {sorted(extra)}"


def test_wait_and_cli_schedule_strict_cp_contract_and_no_orphan_comments(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from argparse import Namespace
    from hermes_cli import aurora_kanban_dispatch as akd

    cp = StructuralFakeCP()
    env = _leased_env()

    # 1. kanban_continue rejects retired parked wait parameters before any HTTP writes
    for bad_args in (
        {"checkpoint": "Waiting on external job", "resume_after_seconds": 14400},
        {"checkpoint": "Waiting on chat", "awaiting": {"kind": "chat", "why": "user reply"}},
        {"checkpoint": "Waiting on card", "wait": {"kind": "card_state", "target_card_id": "t_card2"}},
        {"checkpoint": "Polling", "wake_check": "true"},
        {"checkpoint": "Cooldown", "clock_only": True},
        {"checkpoint": "Watch", "watch": True},
    ):
        out_bad = json.loads(ak.try_tool_dispatch("kanban_continue", bad_args, client=cp, env=env) or "{}")
        assert out_bad["ok"] is False and "kanban_wait" in out_bad["error"], bad_args
        assert cp.calls == [], f"Expected zero HTTP calls for {bad_args}, got {cp.calls}"

    # Self-card wait rejected on kanban_wait with zero HTTP calls
    self_out = json.loads(
        ak.try_tool_dispatch(
            "kanban_wait",
            {"wait": {"kind": "card_state", "target_card_id": "t_card1"}, "deadline_at": "2026-12-03T12:00:00Z"},
            client=cp,
            env=env,
        )
        or "{}"
    )
    assert self_out["ok"] is False and self_out["code"] == "self_card_wait"
    assert cp.calls == []

    # 2. kanban_wait with card_state + gateway/board packs them into predicate on /waits
    out_card = json.loads(
        ak.try_tool_dispatch(
            "kanban_wait",
            {
                "wait": {"kind": "card_state", "target_card_id": "t_123", "gateway": "hub", "board": "infra"},
                "deadline_at": "2026-12-03T12:00:00Z",
            },
            client=cp,
            env=env,
        )
        or "{}"
    )
    assert out_card["ok"] is True
    wait_card = next(b for _m, p, b in cp.calls if p == "/v1/cards/t_card1/waits")
    _assert_cp_create_wait_payload_compatible(wait_card)
    assert wait_card["kind"] == "card_state"
    assert wait_card["target"] == "t_123"
    assert wait_card["target_card_id"] == "t_123"
    assert wait_card["predicate"]["gateway"] == "hub"
    assert wait_card["predicate"]["board"] == "infra"
    assert not any(p.endswith("/comments") for _m, p, _b in cp.calls)
    assert not any(p.endswith("/schedule") for _m, p, _b in cp.calls)

    # 3. wait with top-level args packs args into predicate["args"] on /waits
    cp2 = StructuralFakeCP()
    out_mq = json.loads(
        ak.try_tool_dispatch(
            "kanban_wait",
            {
                "wait": {
                    "kind": "merge_queue",
                    "target": "owner/repo#123",
                    "args": {"lane": "priority"},
                },
                "deadline_at": "2026-12-03T12:00:00Z",
            },
            client=cp2,
            env=env,
        )
        or "{}"
    )
    assert out_mq["ok"] is True
    wait_mq = next(b for _m, p, b in cp2.calls if p == "/v1/cards/t_card1/waits")
    _assert_cp_create_wait_payload_compatible(wait_mq)
    assert wait_mq["predicate"]["args"] == {"lane": "priority"}
    assert "args" not in wait_mq
    assert not any(p.endswith("/schedule") for _m, p, _b in cp2.calls)

    # 4. CLI schedule with external awaiting + wake_check maps to named_probe on /waits with replace_existing=True
    cp3 = StructuralFakeCP()
    monkeypatch.setenv("HERMES_AURORA_KANBAN", "1")
    monkeypatch.setenv("HERMES_AURORA_CP_URL", "http://127.0.0.1:8780")
    rc = akd.try_cli_dispatch(
        "schedule",
        Namespace(
            task_id="t_card1",
            reason="Waiting on vendor webhook",
            until="2026-12-03T12:00:00Z",
            awaiting={"kind": "external", "ref": "https://example.com/job/1"},
            wake_check="curl -fsS https://example.com/job/1",
            json=False,
        ),
        client=cp3,
    )
    assert rc == 0
    wait_ext = next(b for _m, p, b in cp3.calls if p == "/v1/cards/t_card1/waits")
    _assert_cp_create_wait_payload_compatible(wait_ext)
    assert wait_ext["kind"] == "named_probe"
    assert wait_ext["probe_name"] == "https://example.com/job/1"
    assert wait_ext["target"] == "https://example.com/job/1"
    assert wait_ext["wake_check"] == "curl -fsS https://example.com/job/1"
    assert wait_ext["replace_existing"] is True
    assert wait_ext["predicate"]["awaiting"] == {"kind": "external", "ref": "https://example.com/job/1"}
    assert not any(p.endswith("/schedule") for _m, p, _b in cp3.calls)


def test_mixed_case_github_urls_parse_cleanly() -> None:
    from hermes_cli.aurora_structural import normalize_and_validate_wait

    mixed_pr = normalize_and_validate_wait(
        raw_wait={"kind": "github_pr_checks", "target": "https://GitHub.com/Owner/Repo/Pull/123@deadbeef"}
    )
    assert mixed_pr == {
        "kind": "github_pr_checks",
        "repo": "Owner/Repo",
        "pr_number": 123,
        "git_sha": "deadbeef",
        "target": "https://GitHub.com/Owner/Repo/Pull/123@deadbeef",
    }

    mixed_run = normalize_and_validate_wait(
        raw_wait={"kind": "github_run", "target": "HTTPS://WWW.GITHUB.COM/Owner/Repo.GIT/Actions/Runs/456"}
    )
    assert mixed_run == {
        "kind": "github_run",
        "repo": "Owner/Repo",
        "gh_run_id": 456,
        "target": "HTTPS://WWW.GITHUB.COM/Owner/Repo.GIT/Actions/Runs/456",
    }


# Exact mirror of hermes_control_plane/structural_state.py CreateWaitPayload (ConfigDict(extra="forbid"))
_CP_WAIT_BASE_FIELDS: frozenset[str] = frozenset(
    {
        "kind",
        "expected_run_id",
        "lease_token",
        "target",
        "wake_deadline_at",
        "scheduled_until",
        "wake_check",
        "wake_every_seconds",
        "predicate",
        "note",
        "watch",
        "replace_existing",
        "actor",
        "session_id",
    }
)

_CP_CREATE_WAIT_SPEC_ALLOWLISTS: dict[str, frozenset[str]] = {
    "clock": frozenset(),
    "timer": frozenset(),
    "ci": frozenset({"repo", "pr_number", "git_sha", "gh_run_id"}),
    "deploy": frozenset({"repo", "pr_number", "git_sha", "gh_run_id"}),
    "card": frozenset({"target_card_id", "until_statuses", "from_statuses"}),
    "card_state": frozenset({"target_card_id", "until_statuses", "from_statuses"}),
    "card_comment": frozenset({"target_card_id", "author_kinds", "body_prefixes", "exclude_body_prefixes"}),
    "github_pr_merged": frozenset({"repo", "pr_number"}),
    "github_pr_checks": frozenset({"repo", "pr_number", "git_sha"}),
    "github_run": frozenset({"gh_run_id", "repo", "git_sha"}),
    "merge_queue": frozenset({"repo", "pr_number", "git_sha", "gh_run_id"}),
    "release_sha": frozenset({"git_sha", "repo"}),
    "git_ancestor": frozenset({"repo", "git_sha", "branch", "pr_number"}),
    "named_probe": frozenset({"probe_name", "repo"}),
}

_CP_CREATE_WAIT_REQUIRED_FIELDS: dict[str, tuple[str, ...]] = {
    "clock": ("wake_deadline_at",),
    "timer": ("wake_deadline_at",),
    "ci": ("target",),
    "deploy": ("target",),
    "card": ("target_card_id",),
    "card_state": ("target_card_id",),
    "card_comment": (),
    "github_pr_merged": ("repo", "pr_number"),
    "github_pr_checks": ("repo", "pr_number"),
    "github_run": ("gh_run_id",),
    "merge_queue": ("repo",),
    "release_sha": ("git_sha",),
    "git_ancestor": ("repo", "git_sha"),
    "named_probe": ("probe_name",),
}

_SAMPLE_WAITS_BY_KIND: dict[str, dict[str, Any]] = {
    "clock": {"kind": "clock", "args": {"tag": "soak"}},
    "timer": {"kind": "timer", "target": "cooldown-window"},
    "ci": {
        "kind": "ci",
        "target": "https://github.com/softmax-universe/daveey-hermes/pull/5263@abc1234",
        "gh_run_id": 987654,
        "args": {"suite": "check"},
    },
    "deploy": {
        "kind": "deploy",
        "target": "https://github.com/softmax-universe/daveey-hermes/pull/5263@abc1234",
        "pr_number": 5263,
        "gh_run_id": 987655,
        "args": {"host": "hermes-hub"},
    },
    "card": {
        "kind": "card",
        "target": "t_prereq_card",
        "until_statuses": ["done"],
        "from_statuses": ["running"],
    },
    "card_state": {
        "kind": "card_state",
        "target_card_id": "t_prereq_state",
        "until_statuses": ["done", "review"],
        "from_statuses": ["ready", "running"],
    },
    "card_comment": {
        "kind": "card_comment",
        "target_card_id": "t_peer_card",
        "author_kinds": ["human", "agent"],
        "body_prefixes": ["VERDICT:", "READY:"],
        "exclude_body_prefixes": ["WIP:"],
        "predicate": {"after_comment_id": 42},
    },
    "github_pr_merged": {"kind": "github_pr_merged", "target": "example/project#42"},
    "github_pr_checks": {
        "kind": "github_pr_checks",
        "target": "softmax-universe/daveey-hermes#5263@deadbeef",
    },
    "github_run": {
        "kind": "github_run",
        "target": "https://github.com/softmax-universe/daveey-hermes/actions/runs/777888@cafebabe",
    },
    "merge_queue": {
        "kind": "merge_queue",
        "target": "softmax-universe/babybear#1513@feedface",
        "gh_run_id": 555666,
        "args": {"lane": "priority"},
    },
    "release_sha": {
        "kind": "release_sha",
        "target": "softmax-universe/babybear@0123456789abcdef",
    },
    "git_ancestor": {
        "kind": "git_ancestor",
        "target": "softmax-universe/daveey-hermes@fedcba987654",
        "pr_number": 42,
        "branch": "main",
    },
    "named_probe": {
        "kind": "named_probe",
        "probe_name": "hub_socket_ready",
        "repo": "softmax-universe/daveey-hermes-control-plane",
        "args": {"port": 8780},
    },
}


def validate_strict_cp_create_wait_payload(payload: Mapping[str, Any]) -> None:
    """Mirror ``hermes_control_plane.structural_state.CreateWaitPayload`` (``ConfigDict(extra='forbid')``)."""
    from datetime import datetime

    assert isinstance(payload, Mapping), f"CreateWaitPayload must be a mapping, got {type(payload).__name__}"
    kind = payload.get("kind")
    assert isinstance(kind, str) and kind in _CP_CREATE_WAIT_SPEC_ALLOWLISTS, (
        f"Unsupported CreateWaitPayload kind: {kind!r}"
    )
    allowed = _CP_WAIT_BASE_FIELDS | _CP_CREATE_WAIT_SPEC_ALLOWLISTS[kind]
    extra_keys = set(payload.keys()) - allowed
    assert not extra_keys, f"Forbidden extra keys on CreateWaitPayload({kind!r}): {sorted(extra_keys)}"

    for req_field in _CP_CREATE_WAIT_REQUIRED_FIELDS[kind]:
        val = payload.get(req_field)
        assert val is not None, f"{kind} wait missing required field {req_field!r}"
        if isinstance(val, str):
            assert len(val.strip()) >= 1, f"{kind} wait field {req_field!r} must be non-empty"

    for uuid_field in ("expected_run_id", "lease_token"):
        if payload.get(uuid_field) is not None:
            uuid.UUID(str(payload[uuid_field]))

    for ts_field in ("wake_deadline_at", "scheduled_until"):
        if payload.get(ts_field) is not None:
            raw_ts = payload[ts_field]
            assert not isinstance(raw_ts, bool) and isinstance(raw_ts, (str, int, float))
            if isinstance(raw_ts, str):
                datetime.fromisoformat(raw_ts)

    for pos_int_field in ("pr_number", "gh_run_id"):
        if payload.get(pos_int_field) is not None:
            v = payload[pos_int_field]
            assert isinstance(v, int) and not isinstance(v, bool) and v >= 1

    if payload.get("wake_every_seconds") is not None:
        we = payload["wake_every_seconds"]
        assert isinstance(we, int) and not isinstance(we, bool)
    for bool_field in ("watch", "replace_existing"):
        if payload.get(bool_field) is not None:
            assert isinstance(payload[bool_field], bool)
    if "predicate" in payload:
        assert isinstance(payload["predicate"], dict)
    if payload.get("author_kinds") is not None:
        ak_list = payload["author_kinds"]
        assert isinstance(ak_list, list) and set(ak_list) <= {"human", "agent", "system"}
    for status_list_field in ("until_statuses", "from_statuses"):
        if payload.get(status_list_field) is not None:
            st_list = payload[status_list_field]
            assert isinstance(st_list, list) and all(isinstance(s, str) and s for s in st_list)
    for prefix_field in ("body_prefixes", "exclude_body_prefixes"):
        if payload.get(prefix_field) is not None:
            pf_list = payload[prefix_field]
            assert isinstance(pf_list, list) and len(pf_list) >= 1 and all(
                isinstance(p, str) and p.strip() for p in pf_list
            )


def test_aurora_structural_allowlist_matches_cp_create_wait_payload_specs_exactly() -> None:
    from hermes_cli.aurora_structural import CP_WAITS_ENDPOINT_KINDS, _CP_WAIT_KIND_FIELDS

    assert set(CP_WAITS_ENDPOINT_KINDS) == set(_CP_CREATE_WAIT_SPEC_ALLOWLISTS.keys())
    assert set(_CP_WAIT_KIND_FIELDS.keys()) == set(_CP_CREATE_WAIT_SPEC_ALLOWLISTS.keys())
    assert set(_SAMPLE_WAITS_BY_KIND.keys()) == set(CP_WAITS_ENDPOINT_KINDS)
    for kind, expected_fields in _CP_CREATE_WAIT_SPEC_ALLOWLISTS.items():
        assert frozenset(_CP_WAIT_KIND_FIELDS[kind]) == expected_fields

    for forbidden_key in ("args", "gateway", "board", "ref", "metadata", "until", "probe_name"):
        with pytest.raises(AssertionError):
            validate_strict_cp_create_wait_payload(
                {
                    "kind": "merge_queue",
                    "repo": "softmax-universe/babybear",
                    "pr_number": 1513,
                    "wake_deadline_at": "2026-12-04T12:00:00Z",
                    forbidden_key: "forbidden",
                }
            )


class _StrictContractCP(StructuralFakeCP):
    def __init__(self, *, allow_reschedule_endpoint: bool = False) -> None:
        super().__init__()
        self.allow_reschedule_endpoint = allow_reschedule_endpoint

    def _request(
        self,
        method: str,
        path: str,
        *,
        query: Mapping[str, Any] | None = None,
        body: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        if path.endswith("/schedule"):
            if not self.allow_reschedule_endpoint:
                raise AssertionError(f"Forbidden legacy /schedule call on leased worker park: {method} {path}")
            assert body is not None and isinstance(body.get("wait"), Mapping)
            validate_strict_cp_create_wait_payload(body["wait"])
        if method == "POST" and path.endswith("/waits"):
            assert body is not None
            validate_strict_cp_create_wait_payload(body)
        return super()._request(method, path, query=query, body=body)


@pytest.mark.parametrize("kind", sorted(_SAMPLE_WAITS_BY_KIND.keys()))
@pytest.mark.parametrize(
    "tool_mode",
    ["kanban_wait", "kanban_wait_unleased"],
)
def test_all_cp_wait_kinds_across_leased_and_unleased_wait_emit_valid_create_wait_payload(
    kind: str, tool_mode: str
) -> None:
    wait_spec = dict(_SAMPLE_WAITS_BY_KIND[kind])
    probe_cmd = "test -f /var/tmp/hub-ready" if kind == "named_probe" else None
    is_unleased = tool_mode == "kanban_wait_unleased"
    cp = _StrictContractCP(allow_reschedule_endpoint=False)
    env = {"HERMES_AURORA_KANBAN": "1"} if is_unleased else _leased_env()

    args: dict[str, Any] = {
        **({"task_id": "t_card1"} if is_unleased else {}),
        "wait": wait_spec,
        "deadline_at": "2026-12-04T18:00:00Z",
        "note": f"Wait on {kind}",
        "watch": not is_unleased,
        "check_every_seconds": 180,
    }
    if probe_cmd:
        args["wake_check"] = probe_cmd

    out = json.loads(ak.try_tool_dispatch("kanban_wait", args, client=cp, env=env) or "{}")
    assert out.get("ok") is True, f"{tool_mode}({kind}) failed: {out}"
    wait_bodies = [b for m, p, b in cp.calls if m == "POST" and p == "/v1/cards/t_card1/waits"]
    assert len(wait_bodies) == 1
    assert wait_bodies[0]["kind"] == kind
    assert wait_bodies[0]["watch"] is (not is_unleased)
    if is_unleased:
        assert wait_bodies[0]["replace_existing"] is True
        assert "expected_run_id" not in wait_bodies[0]
        assert "lease_token" not in wait_bodies[0]
    else:
        assert "replace_existing" not in wait_bodies[0]
        assert wait_bodies[0]["expected_run_id"] == RUN_UUID
        assert wait_bodies[0]["lease_token"] == LEASE_UUID
    assert cp.cards["t_card1"]["metadata"]["watch"] is (not is_unleased)
    assert not any(m == "PATCH" for m, _p, _b in cp.calls)
    if kind == "card_comment":
        active_wait = next(w for w in cp.cards["t_card1"]["waits"] if w["state"] == "waiting")
        assert active_wait["predicate"]["after_comment_id"] == 42
        assert active_wait["predicate"]["body_prefixes"] == ["VERDICT:", "READY:"]
        assert active_wait["predicate"]["exclude_body_prefixes"] == ["WIP:"]


def test_watch_clock_only_and_awaiting_sync_and_wait_scoped_panel_precedence() -> None:
    from hermes_cli import aurora_kanban_panel as panel
    from hermes_cli.aurora_structural import extract_card_clock_only, extract_card_watch

    cp = StructuralFakeCP()
    env = _leased_env()

    # 1. kanban_wait(..., watch=True) sends watch=True directly in /waits body (zero extra PATCH)
    res_watch = json.loads(
        ak.try_tool_dispatch(
            "kanban_wait",
            {
                "wait": {"kind": "github_pr_checks", "repo": "softmax-universe/daveey-hermes", "pr_number": 5280},
                "deadline_at": "2026-12-04T18:00:00Z",
                "watch": True,
            },
            client=cp,
            env=env,
        )
        or "{}"
    )
    assert res_watch["ok"] is True
    assert not any(m == "PATCH" for m, _p, _b in cp.calls)
    assert cp.cards["t_card1"]["metadata"]["watch"] is True
    assert extract_card_watch(cp.cards["t_card1"]) is True

    # 2. Subsequent leased kanban_wait(..., watch=False, replace_existing=True) clears watch directly via /waits
    cp.cards["t_card1"].update(status="running", current_run_id=RUN_UUID, waits=[])
    res_unwatch = json.loads(
        ak.try_tool_dispatch(
            "kanban_wait",
            {
                "wait": {"kind": "clock"},
                "deadline_at": "2026-12-04T19:00:00Z",
                "watch": False,
                "replace_existing": True,
                "note": "PR #5280 cooldown window",
            },
            client=cp,
            env=env,
        )
        or "{}"
    )
    assert res_unwatch["ok"] is True
    assert not any(m == "PATCH" for m, _p, _b in cp.calls)
    last_wait_body = [b for m, p, b in cp.calls if m == "POST" and p == "/v1/cards/t_card1/waits"][-1]
    assert last_wait_body["watch"] is False
    assert last_wait_body["replace_existing"] is True
    assert cp.cards["t_card1"]["metadata"]["watch"] is False
    assert cp.cards["t_card1"]["metadata"]["clock_only"] is True
    assert extract_card_watch(cp.cards["t_card1"]) is False
    assert extract_card_clock_only(cp.cards["t_card1"]) is True

    # 3. Wait-scoped predicate wins over stale metadata.awaiting / metadata.clock_only in panel readers
    wait_scoped_ci_card = {
        "id": "t_wait_pred_ci",
        "title": "Wait-scoped awaiting & clock_only override stale metadata",
        "status": "scheduled",
        "metadata": {
            "scheduled_until": "2026-12-04T20:00:00Z",
            "clock_only": True,  # stale from previous park
            "awaiting": {"kind": "deploy", "ref": "https://github.com/acme/stale/pull/1"},  # stale
        },
        "waits": [
            {
                "id": "w-ci-live",
                "kind": "clock",
                "state": "waiting",
                "wake_deadline_at": "2026-12-04T20:00:00Z",
                "predicate": {
                    "clock_only": False,
                    "awaiting": {"kind": "ci", "ref": "softmax-universe/daveey-hermes#5280", "why": "Fresh CI check"},
                },
            }
        ],
    }
    panel_ci = panel._aurora_wait_for_panel(wait_scoped_ci_card)
    assert panel_ci is not None
    assert panel_ci["wait_kind"] == "ci"
    assert "5280" in panel_ci["waiting_on"]
    assert panel_ci["prerequisite"] == "Fresh CI check"

    wait_scoped_clock_only_card = {
        "id": "t_wait_pred_clock",
        "title": "Wait-scoped clock_only suppresses CI backstop heuristic",
        "status": "scheduled",
        "metadata": {
            "scheduled_until": "2026-12-04T21:00:00Z",
            "schedule_reason": "PR #5280 soak window",
            "awaiting": {"kind": "ci", "ref": "softmax-universe/daveey-hermes#5280"},  # stale
        },
        "waits": [
            {
                "id": "w-clock-live",
                "kind": "clock",
                "state": "waiting",
                "wake_deadline_at": "2026-12-04T21:00:00Z",
                "predicate": {"clock_only": True, "awaiting": None},
            }
        ],
    }
    panel_clock = panel._aurora_wait_for_panel(wait_scoped_clock_only_card)
    assert panel_clock is not None
    assert panel_clock["wait_kind"] == "clock"
    assert panel_clock["next_actor"] == "the clock"
    assert "backstop_at" not in panel_clock

    # 4. _panel_clock_wait never guesses merge queue / CI / clock-only from schedule_reason prose
    prose_only_clock_card = {
        "id": "t_prose_no_guess",
        "title": "Prose mention of merge queue and CI does not spoof next_actor",
        "status": "scheduled",
        "metadata": {
            "scheduled_until": "2026-12-04T22:00:00Z",
            "schedule_reason": "Waiting on merge queue PR #5280 CI",
        },
    }
    panel_prose = panel._aurora_wait_for_panel(prose_only_clock_card)
    assert panel_prose is not None
    assert panel_prose["wait_kind"] == "clock"
    assert panel_prose["next_actor"] == "the clock"
    assert "backstop_at" not in panel_prose


def test_unleased_kanban_wait_replaces_existing_waits_instead_of_stacking_fan_in() -> None:
    cp = _StrictContractCP(allow_reschedule_endpoint=False)
    # Initial park via worker kanban_wait at 18:00Z with watch=True
    first = json.loads(
        ak.try_tool_dispatch(
            "kanban_wait",
            {
                "wait": {"kind": "merge_queue", "target": "softmax-universe/babybear#1513"},
                "deadline_at": "2026-12-04T18:00:00Z",
                "watch": True,
            },
            client=cp,
            env=_leased_env(),
        )
        or "{}"
    )
    assert first["ok"] is True
    assert cp.cards["t_card1"]["metadata"]["watch"] is True
    assert [w["id"] for w in cp.cards["t_card1"]["waits"] if w["state"] == "waiting"] == ["wait-1"]

    # Non-leased orchestrator / Repo Manager reschedules card earlier to 12:00Z on a new target
    second = json.loads(
        ak.try_tool_dispatch(
            "kanban_wait",
            {
                "task_id": "t_card1",
                "wait": {"kind": "github_pr_checks", "target": "softmax-universe/daveey-hermes#5280"},
                "deadline_at": "2026-12-04T12:00:00Z",
                "note": "Pulled earlier onto PR #5280 checks",
                "watch": False,
                "replace_existing": True,
            },
            client=cp,
            env={"HERMES_AURORA_KANBAN": "1"},
        )
        or "{}"
    )
    assert second["ok"] is True
    second_body = [b for m, p, b in cp.calls if m == "POST" and p == "/v1/cards/t_card1/waits"][-1]
    assert second_body["replace_existing"] is True
    assert second_body["watch"] is False
    active_waits = [w for w in cp.cards["t_card1"]["waits"] if w["state"] == "waiting"]
    cancelled_waits = [w for w in cp.cards["t_card1"]["waits"] if w["state"] == "cancelled"]
    assert len(active_waits) == 1
    assert len(cancelled_waits) == 1 and cancelled_waits[0]["cancel_reason"] == "replaced"
    assert active_waits[0]["kind"] == "github_pr_checks"
    assert active_waits[0]["wake_deadline_at"] == "2026-12-04T12:00:00Z"
    assert cp.cards["t_card1"]["metadata"]["scheduled_until"] == "2026-12-04T12:00:00Z"
    assert cp.cards["t_card1"]["metadata"]["watch"] is False


def test_card_comment_prefix_filters_and_wait_predicate_passthrough_and_validation() -> None:
    cp = _StrictContractCP()
    env = _leased_env()

    # Valid card_comment with body_prefixes (leading whitespace stripped like CP), exclude_body_prefixes, and after_comment_id
    ok = json.loads(
        ak.try_tool_dispatch(
            "kanban_wait",
            {
                "wait": {
                    "kind": "card_comment",
                    "target_card_id": "t_review_peer",
                    "author_kinds": ["agent"],
                    "body_prefixes": ["  VERDICT: APPROVE", "VERDICT: REVISE"],
                    "exclude_body_prefixes": ["  [auto]"],
                    "predicate": {"after_comment_id": 77, "since_comment_id": 70},
                },
                "deadline_at": "2026-12-04T18:00:00Z",
            },
            client=cp,
            env=env,
        )
        or "{}"
    )
    assert ok["ok"] is True
    wait_body = next(b for m, p, b in cp.calls if m == "POST" and p == "/v1/cards/t_card1/waits")
    assert wait_body["body_prefixes"] == ["VERDICT: APPROVE", "VERDICT: REVISE"]
    assert wait_body["exclude_body_prefixes"] == ["[auto]"]
    assert wait_body["predicate"]["body_prefixes"] == ["VERDICT: APPROVE", "VERDICT: REVISE"]
    assert wait_body["predicate"]["exclude_body_prefixes"] == ["[auto]"]
    assert wait_body["predicate"]["after_comment_id"] == 77
    assert wait_body["predicate"]["since_comment_id"] == 70

    # Invalid prefix filters, non-object predicate, or ephemeral wake_check smuggled inside predicate fail closed (400)
    cp_bad = _StrictContractCP()
    for bad_wait in (
        {"kind": "card_comment", "target_card_id": "t_peer", "body_prefixes": []},
        {"kind": "card_comment", "target_card_id": "t_peer", "exclude_body_prefixes": ["   "]},
        {"kind": "card_comment", "target_card_id": "t_peer", "body_prefixes": "VERDICT:"},
        {"kind": "card_comment", "target_card_id": "t_peer", "predicate": "not-a-dict"},
        {"kind": "card_comment", "target_card_id": "t_peer", "predicate": {"wake_check": "sh /tmp/hermes-work/1/w.sh"}},
    ):
        err = json.loads(
            ak.try_tool_dispatch(
                "kanban_wait",
                {"wait": bad_wait, "deadline_at": "2026-12-04T18:00:00Z"},
                client=cp_bad,
                env=env,
            )
            or "{}"
        )
        assert err["ok"] is False and err["status"] == 400, bad_wait
    assert cp_bad.calls == []


def test_tool_wait_preserves_clock_only_boolean_for_clock_and_timer_waits() -> None:
    cp = StructuralFakeCP()
    env = _leased_env()

    for clock_kind in ("clock", "timer"):
        cp.calls.clear()
        cp.cards["t_card1"].update(status="running", current_run_id=RUN_UUID, waits=[])
        res = json.loads(
            ak.try_tool_dispatch(
                "kanban_wait",
                {"wait": {"kind": clock_kind}, "deadline_at": "2026-12-04T18:00:00Z"},
                client=cp,
                env=env,
            )
            or "{}"
        )
        assert res["ok"] is True
        wait_body = next(b for m, p, b in cp.calls if m == "POST" and p == "/v1/cards/t_card1/waits")
        assert wait_body["kind"] == clock_kind
        assert wait_body["predicate"]["clock_only"] is True

    # Explicit predicate.clock_only=False override is still respected
    cp.calls.clear()
    cp.cards["t_card1"].update(status="running", current_run_id=RUN_UUID, waits=[])
    res_override = json.loads(
        ak.try_tool_dispatch(
            "kanban_wait",
            {"wait": {"kind": "clock", "predicate": {"clock_only": False}}, "deadline_at": "2026-12-04T18:00:00Z"},
            client=cp,
            env=env,
        )
        or "{}"
    )
    assert res_override["ok"] is True
    wait_override = next(b for m, p, b in cp.calls if m == "POST" and p == "/v1/cards/t_card1/waits")
    assert wait_override["predicate"]["clock_only"] is False

    # Non-clock wait keeps clock_only=False
    cp.calls.clear()
    cp.cards["t_card1"].update(status="running", current_run_id=RUN_UUID, waits=[])
    res_ci = json.loads(
        ak.try_tool_dispatch(
            "kanban_wait",
            {
                "wait": {"kind": "github_pr_checks", "repo": "softmax-universe/daveey-hermes", "pr_number": 5280},
                "deadline_at": "2026-12-04T18:00:00Z",
            },
            client=cp,
            env=env,
        )
        or "{}"
    )
    assert res_ci["ok"] is True
    wait_ci = next(b for m, p, b in cp.calls if m == "POST" and p == "/v1/cards/t_card1/waits")
    assert wait_ci["predicate"]["clock_only"] is False
