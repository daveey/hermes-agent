"""The one HTTP door of the Aurora backend: control-plane requests and their typed errors.

Every verb of this backend is one or a few control-plane REST calls made through ``AuroraTransport``. Three original
read routes retain bounded JSON, freshly validated by CP on every call; nothing is written to a local file. A failed call surfaces as a member of the persistence error taxonomy, never as
a transport exception:

* no HTTP status (connection refused, timeout, non-JSON body)  -> ``StoreUnavailable``
* 400 / 422                                                     -> ``AuthorityRefusal('invalid_params')``
* 401 / 403                                                     -> ``AuthorityRefusal('permission_denied')``
* 404                                                           -> the caller's typed absence (``None`` or ``NotFound``)
* 409                                                           -> ``AuthorityRefusal(<reason>)`` for a bounded wire reason, else ``Conflict``
* 408 / 429 / 502 / 503 / 504                                   -> ``TransientStoreError``
* any other status                                              -> ``PermanentStoreError``
"""

from __future__ import annotations

import logging
import math
import threading
import time
import urllib.parse
from typing import Any, Callable, Mapping, Optional

from .coordination_cp.conditional_observations import ConditionalObservations, ROUTES
from ..core.errors import (
    AuthorityRefusal,
    Conflict,
    NotFound,
    PermanentStoreError,
    StoreUnavailable,
    TransientStoreError,
)

__all__ = ["DEFAULT_CONTROL_PLANE_URL", "AuroraTransport", "quote"]

logger = logging.getLogger(__name__)

#: Where the control plane listens when nothing configures it (the fork adapter's default).
DEFAULT_CONTROL_PLANE_URL = "http://127.0.0.1:8780"

#: Bounded wire reasons a 409/400 body may name (``AuthorityRefusal`` codes the control plane raises).
_REFUSAL_REASONS = frozenset({
    "revision_conflict", "original_cut_changed", "stale_epoch", "stale_generation", "admission_conflict", "queue_full", "not_found",
    "invalid_params", "session_idle", "session_busy", "admission_started", "unknown_execution",
    "ownership_conflict", "permission_denied", "runtime_coordination_required", "storage_unavailable",
    "turn_lease_lost", "session_deleted", "notice_receiver_not_enrolled",

    'foreign_or_missing_session',
    'completion_authority_unavailable', 'store_id_mismatch', 'card_not_found',
    'card_session_mismatch', 'snapshot_overflow', 'current_run_lease_expired',
    'current_run_mismatch', 'lease_token_mismatch', 'worker_mismatch',
    'current_run_session_mismatch',
    'current_run_transfer_unavailable', 'current_run_attachment_cas_conflict', 'terminal_job_not_pending',
    'lineage_conflict',
    'lineage_ambiguous',
    'inline_owner_foreign_lineage',
    'inline_owner_mismatch',
    'inline_owner_missing_or_expired',
    'inline_owner_generation_changed',
    'session_ended',
    'session_version_conflict',
    'inline_owner_cas_conflict',
    'inline_owner_token_required',
    'producer_conflict',
    'completion_owner_mismatch',
    'completion_claim_conflict',
    'completion_not_claimed',
    'terminal_attachment_conflict',
    'originating_run_mismatch',
    'card_version_conflict',
    'current_run_conflict',
    'active_or_terminal_card_run',
    'newer_or_active_run',
    'originating_profile_mismatch',
    'terminal_binding_mismatch',
    'terminal_hold_mismatch',
    'terminal_ask_mismatch',
    'terminal_ask_profile_mismatch',
    'terminal_ask_shared',
    'terminal_attachment_replaced',
    'terminal_receipt_conflict',
    'terminal_job_already_reconciled',
    'terminal_job_unbound',
    'invalid_payload',
    'payload_digest_mismatch',

    "owner_mismatch", "epoch_exhausted", "revision_exhausted", "runtime_draining",
})
_TRANSIENT_STATUSES = frozenset({408, 429, 502, 503, 504})
_BUSY_STATUSES = frozenset({429, 503})
_GET_RETRY_DELAYS_S = (0.15, 0.5, 1.0)

#: Raised by a request whose answer is a missing row and whose caller wants the typed absence instead.
Missing = Callable[[], Exception]


class _CircuitBreaker:
    """Generation fences keep old in-flight successes from closing a newer outage.

    No network work or sleeps hold the lock. One attempt probes after the cooldown;
    even cancellation releases that probe. A refusal is connectivity, not an outage.
    """

    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.failures = 0
        self.generation = 0
        self.open_until = 0.0
        self.probing = False

    def enter(self) -> tuple[int, bool]:
        with self.lock:
            now = time.monotonic()
            if self.open_until:
                if now < self.open_until or self.probing:
                    raise StoreUnavailable("Aurora circuit open; retry later",
                                           retry_after_ms=max(1, math.ceil((self.open_until - now) * 1000)))
                self.probing = True
                return self.generation, True
            return self.generation, False

    def finish(self, ticket: tuple[int, bool], failed: bool) -> None:
        with self.lock:
            generation, probe = ticket
            if generation != self.generation:
                return
            if failed:
                self.failures += 1
                if probe or self.failures >= 3:
                    self.open_until = time.monotonic() + 2.5
                    self.probing = False
                    self.generation += 1
            elif probe or not self.open_until:
                self.failures = 0
                self.open_until = 0.0
                self.probing = False


def quote(value: str) -> str:
    """A path segment, fully percent-encoded (an id may hold ``/``)."""
    return urllib.parse.quote(str(value), safe="")


def _detail(exc: Any) -> tuple[Optional[str], Optional[str]]:
    """``(reason, text)`` of an error body: ``{"detail": "x"}`` or ``{"detail": {"reason": r, "detail": t}}``."""
    body = getattr(exc, "detail", None)
    detail = body.get("detail") if isinstance(body, Mapping) else body
    if isinstance(detail, Mapping):
        reason = detail.get("reason") or detail.get("code")
        text = detail.get("detail")
        return (str(reason) if reason else None), (str(text) if text is not None else None)
    if isinstance(detail, str):
        return (detail if detail in _REFUSAL_REASONS else None), detail
    if detail is None:
        return None, None
    return None, str(detail)


class AuroraTransport:
    """Control-plane requests over a lazily built ``hermes_cli.control_plane.ControlPlaneClient``.

    ``client`` (anything with ``request(method, path, *, query, body)`` raising ``ControlPlaneError``) is injectable;
    without one the client is built on first use from the environment (``HERMES_CONTROL_PLANE_URL`` /
    ``HERMES_AURORA_CP_URL``, else ``control_plane.url``, else the loopback default; the bearer token likewise).
    """

    def __init__(self, client: Any = None, *, base_url: Optional[str] = None, timeout: Optional[float] = None) -> None:
        self._client = client
        self._base_url = base_url
        self._timeout = timeout
        self._lock = threading.Lock()
        self._closed = False
        self._observations = ConditionalObservations()
        self._circuit = _CircuitBreaker()

    @property
    def base_url(self) -> str:
        client = self._client
        return str(getattr(client, "base_url", "") or self._base_url or "")

    def close(self) -> None:
        self._closed = True
        self._observations.close()

    def _get_client(self) -> Any:
        if self._closed:
            raise StoreUnavailable("aurora backend is closed")
        with self._lock:
            if self._client is None:
                # Imported here: the contracts never import the application layer; only a live transport does.
                from hermes_cli.control_plane import ControlPlaneClient, configured_token, configured_url

                # Supervised gateways may have no exported CP variables; resolve both
                # endpoint and credentials from the same profile's aurora-cp.env.
                url = self._base_url or configured_url(read_file=True) or DEFAULT_CONTROL_PLANE_URL
                token = configured_token(read_file=True)
                self._client = (
                    ControlPlaneClient(url, token=token, timeout=self._timeout)
                    if self._timeout else ControlPlaneClient(url, token=token)
                )
            return self._client

    @staticmethod
    def _is_retryable_get_error(exc: Any) -> bool:
        status = getattr(exc, "status", None)
        if status in _TRANSIENT_STATUSES:
            return True
        return status is None and not str(exc).endswith(": non-JSON response")

    def request(
        self, method: str, path: str, *, query=None, body=None, headers=None,
        entity: str = 'session', entity_id: str = '', missing: Optional[Missing] = None,
    ) -> Optional[dict[str, Any]]:
        if self._closed:
            raise StoreUnavailable('aurora backend is closed')
        kwargs: dict[str, Any] = dict(query=dict(query or {}), headers=None if headers is None else dict(headers),
                                      entity=entity, entity_id=entity_id)
        if (method.upper() == 'POST' and path in ROUTES and isinstance(body, dict)
                and isinstance(body.get('install_id'), str) and isinstance(body.get('profile_home'), str)):
            client = self._get_client()
            identity = (self.base_url, id(client))
            return self._observations.read(self._request, path, body, kwargs, missing, identity)
        return self._request(method, path, body=body, missing=missing, **kwargs)

    def _request(self, method: str, path: str, **kwargs) -> Optional[dict[str, Any]]:
        from hermes_cli.control_plane import ControlPlaneError
        from persistence.core.errors import PersistenceError
        from persistence.core.read_budget import remaining_timeout

        remaining_timeout(15.0)
        ticket = self._circuit.enter()
        failed = True
        try:
            result = self._request_with_retries(method, path, **kwargs)
            failed = False
            return result
        except PersistenceError as exc:
            cause = exc.__cause__
            if isinstance(cause, ControlPlaneError):
                failed = (cause.status in {408, 502, 503, 504}
                          or (cause.status is None and self._is_retryable_get_error(cause)))
            else:
                failed = isinstance(exc, StoreUnavailable)
            raise
        finally:
            self._circuit.finish(ticket, failed)

    def _request_with_retries(
        self,
        method: str,
        path: str,
        *,
        query: Optional[Mapping[str, Any]] = None,
        body: Any = None,
        headers: Optional[Mapping[str, str]] = None,
        entity: str = "session",
        entity_id: str = "",
        missing: Optional[Missing] = None,
    ) -> Optional[dict[str, Any]]:
        """One call, its JSON object answer. A 404 returns ``None`` when ``missing`` is None, else raises ``missing()``.

        Idempotent ``GET`` requests perform bounded retries on transient disconnects/5xx so brief control-plane
        restarts do not cascade into session stalls.
        """
        from hermes_cli.control_plane import ControlPlaneError

        retry_delays: tuple[Optional[float], ...] = (*_GET_RETRY_DELAYS_S, None) if method.upper() == "GET" else (None,)
        query_dict = dict(query or {})
        out: Any = None
        for delay in retry_delays:
            client = self._get_client()
            try:
                kwargs: dict[str, Any] = {"query": query_dict, "body": body}
                if headers is not None:
                    kwargs["headers"] = dict(headers)
                out = self._attempt(client, method, path, kwargs)
                break
            except ControlPlaneError as exc:
                status = exc.status
                if status == 404:
                    if missing is not None:
                        raise missing() from exc
                    return None
                if delay is not None and self._is_retryable_get_error(exc):
                    logger.warning("Aurora %s %s transient failure (%s); retrying in %.2fs", method, path, exc, delay)
                    from persistence.core.read_budget import retry_sleep

                    retry_sleep(delay)
                    continue
                raise self._translate(exc, status, entity, entity_id) from exc
        if not isinstance(out, dict):
            raise PermanentStoreError(f"aurora {method} {path}: expected a JSON object, got {type(out).__name__}")
        return out

    def _attempt(self, client: Any, method: str, path: str, kwargs: dict) -> Any:
        from persistence.core.read_budget import remaining_timeout

        remaining_timeout(15.0)
        result = client.request(method, path, **kwargs)
        remaining_timeout(15.0)
        return result

    @staticmethod
    def _translate(exc: Any, status: Optional[int], entity: str, entity_id: str) -> Exception:
        reason, text = _detail(exc)
        envelope = getattr(exc, "detail", None)
        details = envelope.get("detail") if isinstance(envelope, Mapping) else None
        field = details.get("field") if isinstance(details, Mapping) else None
        field = field if isinstance(field, str) else None
        message = f"aurora {status}: {text or exc}"
        if status is None:
            # No ACK is not proof of no commit. Classify availability without granting a write retry.
            return StoreUnavailable(str(exc))
        if status in (400, 422):
            return AuthorityRefusal(reason or "invalid_params", field=field, detail=text)
        if status in (401, 403):
            return AuthorityRefusal("permission_denied", detail=text)
        if status == 404:
            return NotFound(entity, entity_id)
        if status == 409:
            if reason in {"lock_busy", "lineage_conflict"}:
                return TransientStoreError(message, reason=reason)
            if reason in _REFUSAL_REASONS:
                return AuthorityRefusal(str(reason), field=field, detail=text)
            return Conflict(entity, entity_id)
        if status in _TRANSIENT_STATUSES:
            return TransientStoreError(message, reason="busy" if status in _BUSY_STATUSES else None,
                                       cause="store_unavailable")
        return PermanentStoreError(message)