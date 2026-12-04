"""Unit tests for $HERMES_RUN_RESULT_FILE v1 structured run-exit envelope writer and CLI failure classification."""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from hermes_cli.auth_constants import CODEX_RATE_LIMITED_CODE, AuthError
from hermes_cli.gateway_client import GatewayRPCError


class SubscriptionQuotaUnavailable(RuntimeError):
    def __init__(self, provider: str, model: str, retry_after_at: float | None = None) -> None:
        super().__init__(f"{provider}/{model} quota unavailable")
        self.provider = provider
        self.model = model
        self.retry_after_at = retry_after_at


class SubscriptionAuthUnavailable(RuntimeError):
    def __init__(self, provider: str, model: str) -> None:
        super().__init__(f"{provider}/{model} auth unavailable")
        self.provider = provider
        self.model = model
from hermes_cli.run_exit_envelope import (
    RUN_RESULT_FILE_ENV,
    build_run_exit_envelope,
    normalize_retry_after_at,
    write_cli_failure_envelope,
    write_run_exit_envelope,
)


def test_write_run_exit_envelope_completed_and_preserve_settled(tmp_path: Path) -> None:
    out_file = tmp_path / "run_result.json"
    env = {RUN_RESULT_FILE_ENV: str(out_file)}
    written = write_run_exit_envelope(
        "completed",
        summary="Shipped structural tools",
        completion={"verdict": "approve", "pr": "https://github.com/softmax-universe/daveey-hermes/pull/5040"},
        env=env,
    )
    assert written is not None
    stored = json.loads(out_file.read_text(encoding="utf-8"))
    assert stored == {
        "schema_version": 1,
        "exit_kind": "completed",
        "summary": "Shipped structural tools",
        "completion": {"verdict": "approve", "pr": "https://github.com/softmax-universe/daveey-hermes/pull/5040"},
    }

    # A subsequent CLI non-zero hook with preserve_settled=True MUST NOT clobber the completed envelope.
    skipped = write_cli_failure_envelope(
        result={"failed": True, "failure_reason": "rate_limit", "error": "late teardown noise"},
        provider="anthropic",
        model="claude-opus-5-5",
        env=env,
    )
    assert skipped is None
    assert json.loads(out_file.read_text(encoding="utf-8"))["exit_kind"] == "completed"


def test_write_run_exit_envelope_refuses_symlink(tmp_path: Path) -> None:
    real_target = tmp_path / "victim.json"
    real_target.write_text('{"keep": true}\n', encoding="utf-8")
    link_path = tmp_path / "symlink_result.json"
    link_path.symlink_to(real_target)

    written = write_run_exit_envelope("blocked", summary="Needs human", env={RUN_RESULT_FILE_ENV: str(link_path)})
    assert written is None
    assert json.loads(real_target.read_text(encoding="utf-8")) == {"keep": True}


def test_classify_subscription_quota_unavailable_exception(tmp_path: Path) -> None:
    out_file = tmp_path / "quota.json"
    env = {RUN_RESULT_FILE_ENV: str(out_file)}
    exc = SubscriptionQuotaUnavailable("anthropic", "claude-opus-5-5", 1800000000.0)
    written = write_cli_failure_envelope(exc=exc, env=env)
    assert written is not None
    stored = json.loads(out_file.read_text(encoding="utf-8"))
    assert stored["schema_version"] == 1
    assert stored["exit_kind"] == "quota_exhausted"
    assert stored["provider"] == "anthropic"
    assert stored["model"] == "claude-opus-5-5"
    assert stored["retry_after_at"] == normalize_retry_after_at(1800000000.0)
    assert stored["error_code"] == "subscription_quota_unavailable"


def test_classify_subscription_auth_and_auth_error_exceptions(tmp_path: Path) -> None:
    auth_file = tmp_path / "auth_benched.json"
    exc_auth = SubscriptionAuthUnavailable("openai-codex", "gpt-6.1-sol")
    write_cli_failure_envelope(exc=exc_auth, env={RUN_RESULT_FILE_ENV: str(auth_file)})
    stored_auth = json.loads(auth_file.read_text(encoding="utf-8"))
    assert stored_auth["exit_kind"] == "auth_revoked"
    assert stored_auth["provider"] == "openai-codex"
    assert stored_auth["model"] == "gpt-6.1-sol"

    rl_file = tmp_path / "codex_rl.json"
    exc_rl = AuthError(
        "Codex pool rate-limited",
        provider="openai-codex",
        code=CODEX_RATE_LIMITED_CODE,
        relogin_required=False,
    )
    write_cli_failure_envelope(exc=exc_rl, model="gpt-6.1-sol", env={RUN_RESULT_FILE_ENV: str(rl_file)})
    stored_rl = json.loads(rl_file.read_text(encoding="utf-8"))
    assert stored_rl["exit_kind"] == "quota_exhausted"
    assert stored_rl["provider"] == "openai-codex"
    assert stored_rl["model"] == "gpt-6.1-sol"

    revoked_file = tmp_path / "nous_revoked.json"
    exc_revoked = AuthError(
        "Refresh token revoked",
        provider="nous",
        code="invalid_grant",
        relogin_required=True,
    )
    write_cli_failure_envelope(exc=exc_revoked, model="hermes-4", env={RUN_RESULT_FILE_ENV: str(revoked_file)})
    stored_revoked = json.loads(revoked_file.read_text(encoding="utf-8"))
    assert stored_revoked["exit_kind"] == "auth_revoked"
    assert stored_revoked["provider"] == "nous"
    assert stored_revoked["error_code"] == "invalid_grant"


def test_classify_gateway_rpc_error_and_terminal_event_payload(tmp_path: Path) -> None:
    rpc_file = tmp_path / "rpc_exhausted.json"
    rpc_exc = GatewayRPCError(
        "agent_init_failed",
        code=-32000,
        data={"failure_kind": "exhausted", "provider": "anthropic", "reset_at": 1800000900.0},
    )
    write_cli_failure_envelope(exc=rpc_exc, model="claude-sonnet-5-5", env={RUN_RESULT_FILE_ENV: str(rpc_file)})
    stored_rpc = json.loads(rpc_file.read_text(encoding="utf-8"))
    assert stored_rpc["exit_kind"] == "quota_exhausted"
    assert stored_rpc["provider"] == "anthropic"
    assert stored_rpc["model"] == "claude-sonnet-5-5"
    assert stored_rpc["retry_after_at"] == normalize_retry_after_at(1800000900.0)

    ev_file = tmp_path / "event_auth.json"
    write_cli_failure_envelope(
        result={"failed": True, "failure_reason": "auth", "error": "HTTP 401 token revoked"},
        terminal_event={"failure_kind": "auth_missing", "provider": "xai-oauth"},
        model="grok-4.7",
        env={RUN_RESULT_FILE_ENV: str(ev_file)},
    )
    stored_ev = json.loads(ev_file.read_text(encoding="utf-8"))
    assert stored_ev["exit_kind"] == "auth_revoked"
    assert stored_ev["provider"] == "xai-oauth"
    assert stored_ev["model"] == "grok-4.7"


def test_classify_capability_denied_tcc_exception(tmp_path: Path) -> None:
    class TCCPermissionError(RuntimeError):
        domain = "macos_tcc"
        tcc_service = "screen_capture"
        code = "macos_tcc_denied"

    cap_file = tmp_path / "tcc.json"
    write_cli_failure_envelope(
        exc=TCCPermissionError("ScreenCaptureKit permission denied"),
        env={RUN_RESULT_FILE_ENV: str(cap_file)},
    )
    stored = json.loads(cap_file.read_text(encoding="utf-8"))
    assert stored["exit_kind"] == "capability_denied"
    assert stored["error_code"] == "macos_tcc_denied"
    assert stored["capability"] == {
        "domain": "macos_tcc",
        "category": "macos_tcc",
        "service": "screen_capture",
        "detail": "ScreenCaptureKit permission denied",
    }


def test_failure_summary_keeps_final_exception_line() -> None:
    final = "persistence.core.errors.PermanentStoreError: remote_epoch_forbidden"
    summary = "Gateway could not start:\n" + "  traceback frame\n" * 150 + final
    envelope = build_run_exit_envelope("task_error", summary=summary)
    assert len(envelope["summary"]) <= 1200
    assert envelope["summary"].startswith("Gateway could not start:")
    assert envelope["summary"].endswith(final)
    assert build_run_exit_envelope("task_error", summary=final)["summary"] == final
    # Success/settlement summaries keep their existing leading-summary semantics.
    assert build_run_exit_envelope("completed", summary=summary)["summary"] == summary[:1200]


def test_build_run_exit_envelope_rejects_unknown_kind() -> None:
    with pytest.raises(ValueError, match="Unsupported exit_kind"):
        build_run_exit_envelope("bogus_kind")
