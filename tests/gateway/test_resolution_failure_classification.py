"""Resolution infrastructure failures must not trigger CLI credential-revocation holds."""
import json

import pytest

from agent.class_routing.policy import ModelRoutingError
from agent.class_routing.state import RoutingStoreError
from gateway.config import Platform
from gateway.run_turn_runner import _resolution_failure_reply
from hermes_cli.auth import AuthError
from hermes_cli.run_exit_envelope import write_cli_failure_envelope
from persistence.core.errors import StoreUnavailable


def _wrapped(exc, mode):
    if mode == "direct":
        return exc
    inner = RuntimeError("provider resolution failed")
    outer = RuntimeError("model resolution failed")
    if mode == "cause":
        inner.__cause__ = exc
        outer.__cause__ = inner
    else:
        inner.__context__ = exc
        outer.__context__ = inner
    return outer


@pytest.mark.parametrize("platform", [Platform.LOCAL, Platform.TELEGRAM])
@pytest.mark.parametrize("mode", ["direct", "cause", "context"])
@pytest.mark.parametrize("factory,reason,exit_kind", [
    (lambda: RoutingStoreError(0, "Model routing requires Aurora; local routing storage is retired"),
     "model_routing", "task_error"),
    (lambda: ModelRoutingError("No eligible routes"), "model_routing", "task_error"),
    (lambda: StoreUnavailable("store offline"), "store_unavailable", "task_error"),
    (lambda: OSError("CA bundle missing"), "host_error", "task_error"),
    (lambda: RuntimeError("unexpected resolver failure"), "host_error", "task_error"),
    (lambda: AuthError("credential revoked"), "auth_permanent", "auth_revoked"),
    (lambda: AuthError("quota reached", code="codex_rate_limited"), "rate_limit", "quota_exhausted"),
])
def test_resolution_failure_classification(platform, mode, factory, reason, exit_kind, tmp_path):
    exc = _wrapped(factory(), mode)
    text, actual_reason, retryable = _resolution_failure_reply(exc, platform)
    assert actual_reason == reason
    assert retryable is False
    if reason in {"model_routing", "store_unavailable", "host_error"}:
        from agent.error_surface import build_error_surface_from_result

        surface = build_error_surface_from_result(
            {"failed": True, "failure_reason": actual_reason, "failure_retryable": retryable, "error": str(exc)},
        )
        assert surface == {"layer": "gateway", "code": reason, "retryable": False}
    if platform == Platform.LOCAL and reason != "rate_limit":
        assert str(exc) in text
    target = tmp_path / "result.json"
    envelope = write_cli_failure_envelope(
        result={"failed": True, "failure_reason": actual_reason, "error": str(exc)},
        env={"HERMES_RUN_RESULT_FILE": str(target)},
    )
    assert envelope is not None
    assert envelope["exit_kind"] == exit_kind
    assert json.loads(target.read_text())["exit_kind"] == exit_kind


def test_auth_error_wrapping_host_error_keeps_credential_verdict():
    exc = AuthError("credential unavailable")
    exc.__cause__ = OSError("credential file unreadable")
    assert _resolution_failure_reply(exc, Platform.LOCAL)[1:] == ("auth_permanent", False)
