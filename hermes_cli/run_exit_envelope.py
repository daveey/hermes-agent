"""Structured run-exit envelope writer for ``$HERMES_RUN_RESULT_FILE`` (v1 contract).

Eliminates stdout/stderr regex scraping by writing a versioned JSON envelope directly from:
  1. Leased Kanban settlement tools (``completed``, ``blocked``, ``scheduled``)
  2. Oneshot CLI error exits (``quota_exhausted``, ``auth_revoked``, ``capability_denied``, ``task_error``)
"""
from __future__ import annotations

from datetime import UTC, datetime
import json
import logging
import math
import os
from pathlib import Path
import tempfile
from typing import Any, Mapping

_log = logging.getLogger(__name__)

RUN_RESULT_FILE_ENV = "HERMES_RUN_RESULT_FILE"  # health: allow HX002 -- structured run-exit envelope path injected by worker daemon

VALID_EXIT_KINDS: frozenset[str] = frozenset(
    {
        "completed",
        "blocked",
        "scheduled",
        "quota_exhausted",
        "auth_revoked",
        "capability_denied",
        "task_error",
    }
)
SETTLEMENT_EXIT_KINDS: frozenset[str] = frozenset({"completed", "blocked", "scheduled"})

_QUOTA_FAILURE_REASONS: frozenset[str] = frozenset(
    {"rate_limit", "upstream_rate_limit", "billing", "quota", "quota_exceeded"}
)
_AUTH_FAILURE_REASONS: frozenset[str] = frozenset({"auth", "auth_permanent", "auth_missing", "auth_revoked"})
_CAPABILITY_FAILURE_REASONS: frozenset[str] = frozenset(
    {"capability_denied", "device_tcc", "macos_tcc", "ios_device", "permission_denied"}
)


def _clean_str(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    stripped = value.strip()
    return stripped or None


def normalize_retry_after_at(value: Any) -> str | None:
    """Normalize an epoch timestamp or ISO-8601 string into a UTC ISO-8601 string."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, datetime):
        dt = value.astimezone(UTC) if value.tzinfo else value.replace(tzinfo=UTC)
        return dt.isoformat()
    if isinstance(value, (int, float)):
        fval = float(value)
        if not math.isfinite(fval) or fval <= 0.0 or fval >= 32503680000.0:
            return None
        # Small positive numbers (< 1e8) represent relative retry-after seconds rather than epoch seconds.
        if fval < 100_000_000.0:
            fval = datetime.now(UTC).timestamp() + fval
        return datetime.fromtimestamp(fval, tz=UTC).isoformat()
    if isinstance(value, str):
        raw = value.strip()
        if not raw:
            return None
        try:
            as_num = float(raw)
        except ValueError:
            try:
                dt = datetime.fromisoformat(raw)
            except ValueError:
                return None
            dt_utc = dt.astimezone(UTC) if dt.tzinfo else dt.replace(tzinfo=UTC)
            return dt_utc.isoformat()
        return normalize_retry_after_at(as_num)
    return None


def build_run_exit_envelope(
    exit_kind: str,
    *,
    summary: str | None = None,
    provider: str | None = None,
    model: str | None = None,
    retry_after_at: Any = None,
    error_code: str | None = None,
    capability: Mapping[str, Any] | None = None,
    completion: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Construct a schema-valid v1 run-exit envelope dictionary."""
    kind = str(exit_kind or "").strip()
    if kind not in VALID_EXIT_KINDS:
        raise ValueError(f"Unsupported exit_kind {exit_kind!r}; expected one of {sorted(VALID_EXIT_KINDS)}")
    envelope: dict[str, Any] = {
        "schema_version": 1,
        "exit_kind": kind,
    }
    clean_summary = _clean_str(summary)
    if clean_summary is not None:
        envelope["summary"] = (
            clean_summary[:400] + "\n... [truncated] ...\n" + clean_summary[-779:]
            if kind not in SETTLEMENT_EXIT_KINDS and len(clean_summary) > 1200
            else clean_summary[:1200]
        )
    clean_provider = _clean_str(provider)
    if clean_provider is not None:
        envelope["provider"] = clean_provider
    clean_model = _clean_str(model)
    if clean_model is not None:
        envelope["model"] = clean_model
    norm_retry = normalize_retry_after_at(retry_after_at)
    if norm_retry is not None:
        envelope["retry_after_at"] = norm_retry
    clean_err_code = _clean_str(error_code)
    if clean_err_code is not None:
        envelope["error_code"] = clean_err_code
    if isinstance(capability, Mapping) and capability:
        envelope["capability"] = dict(capability)
    if isinstance(completion, Mapping):
        envelope["completion"] = dict(completion)
    return envelope


def read_existing_exit_kind(path: Path) -> str | None:
    """Return the existing envelope's ``exit_kind`` if ``path`` holds a valid v1 envelope."""
    try:
        if path.is_symlink() or not path.is_file():
            return None
        parsed = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, UnicodeDecodeError, ValueError, TypeError):
        return None
    if not isinstance(parsed, dict) or parsed.get("schema_version") != 1:
        return None
    kind = _clean_str(parsed.get("exit_kind"))
    return kind if kind in VALID_EXIT_KINDS else None


def write_run_exit_envelope(
    exit_kind: str,
    *,
    summary: str | None = None,
    provider: str | None = None,
    model: str | None = None,
    retry_after_at: Any = None,
    error_code: str | None = None,
    capability: Mapping[str, Any] | None = None,
    completion: Mapping[str, Any] | None = None,
    env: Mapping[str, str] | None = None,
    preserve_settled: bool = False,
) -> dict[str, Any] | None:
    """Atomically write the v1 run-exit envelope to ``$HERMES_RUN_RESULT_FILE`` when set.

    Returns the written envelope dict when ``HERMES_RUN_RESULT_FILE`` was set and written,
    or ``None`` if unset, skipped due to ``preserve_settled``, or an I/O error occurred.
    """
    envelope = build_run_exit_envelope(
        exit_kind,
        summary=summary,
        provider=provider,
        model=model,
        retry_after_at=retry_after_at,
        error_code=error_code,
        capability=capability,
        completion=completion,
    )
    src_env = os.environ if env is None else env
    raw_path = _clean_str(src_env.get(RUN_RESULT_FILE_ENV))
    if not raw_path:
        return None

    target = Path(raw_path)
    try:
        if target.is_symlink():
            _log.warning("refusing to write run exit envelope through symlink %s", target)
            return None
        if preserve_settled and read_existing_exit_kind(target) in SETTLEMENT_EXIT_KINDS:
            return None
        target.parent.mkdir(parents=True, exist_ok=True)
        payload_text = json.dumps(envelope, ensure_ascii=False, indent=2) + "\n"
        tmp_path: str | None = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="w",
                encoding="utf-8",
                dir=str(target.parent),
                prefix=f".{target.name}.",
                suffix=".tmp",
                delete=False,
            ) as fh:
                tmp_path = fh.name
                fh.write(payload_text)
                fh.flush()
            os.chmod(tmp_path, 0o600)
            os.replace(tmp_path, target)
            tmp_path = None
        finally:
            if tmp_path is not None:
                try:
                    os.unlink(tmp_path)
                except OSError:
                    pass
        return envelope
    except OSError as exc:
        _log.debug("failed to write run exit envelope %s: %s", target, exc)
        return None


def _extract_exc_retry_after(exc: BaseException) -> Any:
    for attr in ("resets_at", "pool_resets_at", "retry_after_at", "retry_after", "reset_at", "cooldown_until"):
        val = getattr(exc, attr, None)
        if val is not None:
            return val
    body = getattr(exc, "body", None)
    if isinstance(body, Mapping):
        err_obj = body.get("error")
        if isinstance(err_obj, Mapping):
            for key in ("resets_at", "retry_after_at", "retry_after", "reset_at"):
                if err_obj.get(key) is not None:
                    return err_obj[key]
    data = getattr(exc, "data", None)
    if isinstance(data, Mapping):
        for key in ("reset_at", "resets_at", "retry_after_at", "retry_after"):
            if data.get(key) is not None:
                return data[key]
    response = getattr(exc, "response", None)
    headers = getattr(response, "headers", None)
    if isinstance(headers, Mapping):
        ra = headers.get("retry-after") or headers.get("Retry-After")
        if ra is not None:
            return ra
    return None


def _classify_from_exception(
    exc: BaseException,
    *,
    default_provider: str | None = None,
    default_model: str | None = None,
) -> dict[str, Any] | None:
    """Classify an unhandled provider/auth/capability exception directly from its structured attributes."""
    seen: set[int] = set()
    cur: BaseException | None = exc
    primary_provider = default_provider
    primary_model = default_model

    while cur is not None and id(cur) not in seen:
        seen.add(id(cur))
        cls_name = type(cur).__name__

        # Unwrap ProviderFallbackError to its primary failure cause first.
        failures = getattr(cur, "failures", None)
        if cls_name == "ProviderFallbackError" and isinstance(failures, (list, tuple)) and failures:
            first = failures[0]
            if isinstance(first, tuple) and len(first) == 3 and isinstance(first[2], BaseException):
                primary_provider = _clean_str(first[0]) or primary_provider
                primary_model = _clean_str(first[1]) or primary_model
                cur = first[2]
                continue

        prov = _clean_str(getattr(cur, "provider", None)) or primary_provider
        mod = _clean_str(getattr(cur, "model", None)) or primary_model
        retry_at = _extract_exc_retry_after(cur)
        status_code = getattr(cur, "status_code", None)
        if not isinstance(status_code, int) or isinstance(status_code, bool):
            raw_status = getattr(cur, "status", None)
            status_code = raw_status if isinstance(raw_status, int) and not isinstance(raw_status, bool) else None

        # 1. GatewayRPCError carrying structured credential_failure data
        rpc_data = getattr(cur, "data", None)
        if isinstance(rpc_data, Mapping) and rpc_data.get("failure_kind"):
            fk = _clean_str(rpc_data.get("failure_kind")) or ""
            d_prov = _clean_str(rpc_data.get("provider")) or prov
            d_mod = _clean_str(rpc_data.get("model")) or mod
            d_reset = rpc_data.get("reset_at") or retry_at
            if fk == "exhausted":
                return build_run_exit_envelope(
                    "quota_exhausted",
                    summary=str(cur),
                    provider=d_prov,
                    model=d_mod,
                    retry_after_at=d_reset,
                    error_code=_clean_str(str(cur)) or "quota_exhausted",
                )
            if fk in ("auth_missing", "auth_revoked"):
                return build_run_exit_envelope(
                    "auth_revoked",
                    summary=str(cur),
                    provider=d_prov,
                    model=d_mod,
                    retry_after_at=d_reset,
                    error_code=fk,
                )

        # 2. Capability / macOS TCC / iOS device exceptions
        cap_attr = getattr(cur, "capability", None)
        cap_domain = _clean_str(getattr(cur, "domain", None))
        tcc_service = _clean_str(getattr(cur, "tcc_service", None) or getattr(cur, "service", None))
        if isinstance(cap_attr, Mapping) and cap_attr:
            return build_run_exit_envelope(
                "capability_denied",
                summary=str(cur),
                provider=prov,
                model=mod,
                error_code=_clean_str(getattr(cur, "code", None)) or "capability_denied",
                capability=cap_attr,
            )
        if cap_domain in ("macos_tcc", "ios_device") or cls_name in ("TCCPermissionError", "CapabilityDeniedError"):
            domain = cap_domain or "macos_tcc"
            return build_run_exit_envelope(
                "capability_denied",
                summary=str(cur),
                provider=prov,
                model=mod,
                error_code=_clean_str(getattr(cur, "code", None)) or f"{domain}_denied",
                capability={
                    "domain": domain,
                    "category": _clean_str(getattr(cur, "category", None)) or domain,
                    **({"service": tcc_service} if tcc_service else {}),
                    "detail": str(cur)[:600],
                },
            )

        # 3. SubscriptionQuotaUnavailable / SubscriptionAuthUnavailable / ProviderCredentialsExhaustedError
        if cls_name in ("SubscriptionQuotaUnavailable", "ProviderCredentialsExhaustedError"):
            return build_run_exit_envelope(
                "quota_exhausted",
                summary=str(cur),
                provider=prov,
                model=mod,
                retry_after_at=retry_at,
                error_code="subscription_quota_unavailable"
                if cls_name == "SubscriptionQuotaUnavailable"
                else "credentials_exhausted",
            )
        if cls_name == "SubscriptionAuthUnavailable":
            return build_run_exit_envelope(
                "auth_revoked",
                summary=str(cur),
                provider=prov,
                model=mod,
                retry_after_at=retry_at,
                error_code="subscription_auth_unavailable",
            )

        # 4. hermes_cli.auth.AuthError
        if cls_name == "AuthError":
            is_rl = False
            try:
                from hermes_cli.auth import is_rate_limited_auth_error

                is_rl = bool(is_rate_limited_auth_error(cur))
            except (ImportError, AttributeError, TypeError, ValueError):
                is_rl = status_code == 429
            kind = "quota_exhausted" if (is_rl or status_code == 429) else "auth_revoked"
            return build_run_exit_envelope(
                kind,
                summary=str(cur),
                provider=prov,
                model=mod,
                retry_after_at=retry_at,
                error_code=_clean_str(getattr(cur, "code", None)) or kind,
            )

        # 5. Provider SDK HTTP 429 / 401 exceptions (openai / anthropic / httpx)
        if status_code == 429 or cls_name in ("RateLimitError", "QuotaExhaustedError", "ResourceExhausted"):
            return build_run_exit_envelope(
                "quota_exhausted",
                summary=str(cur),
                provider=prov,
                model=mod,
                retry_after_at=retry_at,
                error_code=_clean_str(getattr(cur, "code", None)) or "http_429",
            )
        if status_code == 401 or cls_name in ("AuthenticationError", "ProviderNotConfiguredError"):
            return build_run_exit_envelope(
                "auth_revoked",
                summary=str(cur),
                provider=prov,
                model=mod,
                retry_after_at=retry_at,
                error_code=_clean_str(getattr(cur, "code", None)) or "http_401",
            )

        cur = cur.__cause__ or cur.__context__
    return None


def write_cli_failure_envelope(
    *,
    result: Mapping[str, Any] | None = None,
    terminal_event: Mapping[str, Any] | None = None,
    exc: BaseException | None = None,
    provider: str | None = None,
    model: str | None = None,
    credentials_rate_limited: bool = False,
    credentials_terminal: bool = False,
    fallback_summary: str | None = None,
    env: Mapping[str, str] | None = None,
) -> dict[str, Any] | None:
    """Write a structured failure envelope on non-zero oneshot CLI exit without overwriting a settled run."""
    src_env = os.environ if env is None else env
    if not _clean_str(src_env.get(RUN_RESULT_FILE_ENV)):
        return None

    if exc is not None:
        classified = _classify_from_exception(exc, default_provider=provider, default_model=model)
        if classified is not None:
            return write_run_exit_envelope(
                classified["exit_kind"],
                summary=classified.get("summary") or fallback_summary,
                provider=classified.get("provider"),
                model=classified.get("model"),
                retry_after_at=classified.get("retry_after_at"),
                error_code=classified.get("error_code"),
                capability=classified.get("capability"),
                env=src_env,
                preserve_settled=True,
            )

    merged: dict[str, Any] = {}
    if isinstance(terminal_event, Mapping):
        merged.update(terminal_event)
    if isinstance(result, Mapping):
        merged.update(result)

    surface = merged.get("error_surface") if isinstance(merged.get("error_surface"), Mapping) else {}
    reason = (_clean_str(merged.get("failure_reason")) or _clean_str(surface.get("code")) or "").lower()
    failure_kind = (_clean_str(merged.get("failure_kind")) or "").lower()

    eff_provider = (
        _clean_str(merged.get("provider"))
        or _clean_str(surface.get("provider"))
        or _clean_str(provider)
    )
    eff_model = (
        _clean_str(merged.get("model"))
        or _clean_str(surface.get("model"))
        or _clean_str(model)
    )
    retry_at = (
        merged.get("retry_after_at")
        or merged.get("resets_at")
        or merged.get("reset_at")
        or merged.get("cooldown_until")
        or merged.get("retry_after")
        or surface.get("reset_at")
    )
    summary = (
        _clean_str(merged.get("error"))
        or _clean_str(surface.get("message"))
        or _clean_str(fallback_summary)
        or (_clean_str(str(exc)) if exc is not None else None)
    )
    cap_dict = merged.get("capability") if isinstance(merged.get("capability"), Mapping) else None

    if (
        credentials_rate_limited
        or failure_kind == "exhausted"
        or reason in _QUOTA_FAILURE_REASONS
        or (reason == "auth" and bool(merged.get("auth_pool_transient")))
    ):
        exit_kind = "quota_exhausted"
        err_code = reason or failure_kind or "quota_exhausted"
    elif (
        credentials_terminal
        or failure_kind in ("auth_missing", "auth_revoked")
        or reason in _AUTH_FAILURE_REASONS
    ):
        exit_kind = "auth_revoked"
        err_code = reason or failure_kind or "auth_revoked"
    elif cap_dict is not None or reason in _CAPABILITY_FAILURE_REASONS or failure_kind in _CAPABILITY_FAILURE_REASONS:
        exit_kind = "capability_denied"
        err_code = _clean_str(merged.get("error_code")) or reason or failure_kind or "capability_denied"
    else:
        exit_kind = "task_error"
        err_code = _clean_str(merged.get("error_code")) or reason or None

    return write_run_exit_envelope(
        exit_kind,
        summary=summary,
        provider=eff_provider,
        model=eff_model,
        retry_after_at=retry_at,
        error_code=err_code,
        capability=cap_dict,
        env=src_env,
        preserve_settled=True,
    )
