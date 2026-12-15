"""Thin REST/SSE client for an external Aurora control plane (``control_plane.url``).

When ``control_plane.url`` (or ``HERMES_CONTROL_PLANE_URL``) is set, the board lives on Aurora:
``hermes kanban`` and the desktop drawers talk to it over HTTP and keep NO local board, lease or
origin-forward state. Unset, nothing here runs and upstream's local board is untouched.

Endpoints used (all JSON):
  GET  /v1/cards[?status=&lane=&session=]    GET  /v1/cards/{id}
  POST /v1/cards                             POST /v1/cards/{id}/comments
  POST /v1/cards/{id}/{action}               (release, archive, unblock, complete, block, reclaim)
  GET  /v1/state                             {cursor, computed_at, sessions, open_cards, lanes}
  GET  /v1/state/stream                      SSE: one ``snapshot`` then ``delta`` frames (id = cursor)
  POST /v1/state/actions                     {"action", "card_id", "actor", "note"}
  GET  /v1/sessions/{id}/events?after=N      card notices for one chat (see session_events_bridge)
"""

from __future__ import annotations

import json
import os
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, Iterator, Mapping, Optional

from hermes_cli import aurora_env
from hermes_cli.aurora_pytest_guard import (
    is_live_control_plane_url as _is_live_control_plane_url,
    pytest_live_aurora_blocked as _pytest_live_aurora_blocked,
)

URL_ENV = "HERMES_CONTROL_PLANE_URL"
URL_ENVS = aurora_env.URL_ENV_KEYS
TOKEN_ENV = "HERMES_CONTROL_PLANE_TOKEN"
TOKEN_ENVS = aurora_env.TOKEN_ENV_KEYS
CARD_ACTIONS = frozenset({"release", "archive", "unblock", "complete", "block", "reclaim"})
OPERATOR_ACTIONS = ("release", "archive")  # always offered, whatever the card's status
_COMPLETION_OUTCOME_VALUES = ("passed", "failed", "partial", "unverified")
_NOT_MODIFIED = object()


def build_lease_complete_body(
    lease_token: str,
    *,
    summary: Optional[str] = None,
    result: Optional[str] = None,
    next_status: str = "done",
    metadata: Optional[dict[str, Any]] = None,
    session_id: Optional[str] = None,
    completion: Optional[dict[str, Any]] = None,
    exit_envelope: Optional[dict[str, Any]] = None,
    completion_outcome: Optional[str] = None,
) -> dict[str, Any]:
    """Build the JSON request body for ``POST /v1/leases/{run_id}/complete``."""
    resolved_outcome: Optional[str] = completion_outcome
    if isinstance(resolved_outcome, str):
        norm = resolved_outcome.strip().lower()
        if norm in _COMPLETION_OUTCOME_VALUES:
            resolved_outcome = norm
    elif resolved_outcome is None and isinstance(metadata, dict):
        raw = metadata.get("completion_outcome")
        if isinstance(raw, str):
            norm = raw.strip().lower()
            if norm in _COMPLETION_OUTCOME_VALUES:
                resolved_outcome = norm
    return {
        k: v
        for k, v in {
            "lease_token": lease_token,
            "summary": summary,
            "result": result,
            "next_status": next_status,
            "metadata": metadata,
            "session_id": session_id,
            "completion": completion,
            "exit_envelope": exit_envelope,
            "completion_outcome": resolved_outcome,
        }.items()
        if v is not None
    }


class ControlPlaneError(RuntimeError):
    """An Aurora call failed (transport error, non-2xx, or a non-JSON body)."""

    def __init__(self, message: str, *, status: Optional[int] = None, detail: Any = None) -> None:
        super().__init__(message)
        self.status = status
        self.detail = detail

    def __str__(self) -> str:
        detail = self.detail
        if isinstance(detail, Mapping):
            detail = detail.get("detail", detail)
        if self.status == 409 and isinstance(detail, Mapping) and detail.get("code") == "duplicate_open_card_candidate":
            lines = ["HTTP 409 duplicate_open_card_candidate: matching open cards:"]
            for card in detail.get("candidates", []):
                lines.append(
                    f"  {card.get('id')} [{card.get('status')}] {card.get('title')} "
                    f"branch={card.get('branch_name') or card.get('branch') or '-'} "
                    f"touch_paths={json.dumps(card.get('touch_paths') or [])}"
                )
            lines.append("Attach context with hermes kanban comment <card_id> <text>; "
                         "if genuinely distinct, pass --confirm-distinct-from <card_id>[,...] "
                         "(tool: confirm_distinct_from).")
            return "\n".join(lines)
        if self.status == 422 and detail == "nonempty_touch_set_justification_required":
            return (super().__str__() + " Hint: pass --justification TEXT, --touch-paths JSON "
                    "and --expected-versions JSON to hermes kanban unlink "
                    "(tool: justification, touch_paths, expected_versions); both maps must "
                    "name both cards and match their frozen touch sets/current versions.")
        return super().__str__()

    @property
    def status_code(self) -> Optional[int]:
        return self.status


def _unwrap_card(out: Any) -> Any:
    """Aurora wraps a card as ``{"card": {...}, "runs": ..., "comments": ...}``; accept bare and ``task`` too."""
    if isinstance(out, dict):
        for key in ("card", "task"):
            if isinstance(out.get(key), dict):
                return out[key]
    return out


def _section(config: Optional[Mapping[str, Any]]) -> Mapping[str, Any]:
    if config is None:
        try:
            from hermes_cli.config import load_config_readonly
            config = load_config_readonly()
        except Exception:  # health: allow BLE001 -- an unreadable config means "not configured", never a crash
            return {}
    section = (config or {}).get("control_plane")
    return section if isinstance(section, Mapping) else {}


def configured_url(config: Optional[Mapping[str, Any]] = None,
                   env: Optional[Mapping[str, str]] = None,
                   *,
                   read_file: bool = False) -> str:
    """The Aurora base URL, or ``""`` when the control plane is not configured (env beats config)."""
    src = os.environ if env is None else env
    url = aurora_env.resolve_cp_url(env if read_file else src, keys=URL_ENVS, read_file=read_file)
    if not url:
        url = str(_section(config).get("url") or "").strip().rstrip("/")
    return url


def configured_token(config: Optional[Mapping[str, Any]] = None,
                     env: Optional[Mapping[str, str]] = None,
                     *,
                     read_file: bool = False) -> Optional[str]:
    """Bearer token from control-plane token envs or the env var named by ``control_plane.token_env``."""
    src = os.environ if env is None else env
    token = aurora_env.resolve_cp_token(env if read_file else src, keys=TOKEN_ENVS, read_file=read_file)
    if not token:
        name = str(_section(config).get("token_env") or "").strip()
        token = str(src.get(name) or "").strip() if name else ""
    return token or None


def _q(value: str) -> str:
    return urllib.parse.quote(str(value), safe="")


def _decode_json_error_detail(raw: str) -> Any:
    try:
        return json.loads(raw)
    except ValueError:
        return raw


def _get_test_client_override() -> Any:
    try:
        from hermes_cli import aurora_sessions as _aurora_sessions
        return getattr(_aurora_sessions, "_TEST_CLIENT_OVERRIDE", None)
    except ImportError:
        return None


class _BaseAuroraClient:
    """Shared HTTP transport, pytest isolation guard, error mapping, and card/lease operations."""

    base_url: str = ""
    _env: Optional[Mapping[str, str]] = None

    def _auth_token(self) -> Optional[str]:
        return None

    def _request_timeout(self) -> float:
        return 15.0

    def _worker_provenance_headers(self) -> dict[str, str]:
        src_env = os.environ if self._env is None else self._env
        raw_card_id = src_env.get("HERMES_CONTROL_PLANE_CARD_ID")  # health: allow HX002 -- propagate leased worker card id to Aurora CP DAG mutation fence
        card_id = str(raw_card_id or "").strip()
        if not card_id:
            return {}
        raw_role = src_env.get("HERMES_WORKER_CARD_ROLE")  # health: allow HX002 -- propagate leased worker card role to Aurora CP DAG mutation fence
        if raw_role is not None:
            role = str(raw_role).strip() or "worker"
        else:
            from hermes_cli.kanban_aurora_tools import resolve_worker_card_role

            role = resolve_worker_card_role(
                env=self._env,
                base_url=self.base_url,
                token=self._auth_token(),
            )
        return {
            "X-Hermes-Worker-Card-Id": card_id,
            "X-Hermes-Worker-Role": role,
        }

    def _make_error(
        self,
        message: str,
        *,
        status: Optional[int] = None,
        detail: Any = None,
    ) -> ControlPlaneError:
        return ControlPlaneError(message, status=status, detail=detail)

    def _invalidate_cache(self, card_id: Optional[str] = None) -> None:
        pass

    def _call(
        self,
        method: str,
        path: str,
        *,
        query: Optional[Mapping[str, Any]] = None,
        body: Any = None,
    ) -> Any:
        raise NotImplementedError

    def _open(
        self,
        method: str,
        path: str,
        *,
        query: Optional[Mapping[str, Any]] = None,
        body: Any = None,
        accept: str = "application/json",
        timeout: Optional[float] = None,
        extra_headers: Optional[Mapping[str, str]] = None,
        omit_empty_query: bool = True,
        pass_304: bool = False,
    ):
        if _pytest_live_aurora_blocked() and _is_live_control_plane_url(self.base_url):
            raise self._make_error(
                f"Refusing live Aurora Control Plane call ({method} {self.base_url}{path}) inside pytest. "
                "Mock the client, bind a test server on an ephemeral port, or set HERMES_AURORA_ALLOW_IN_PYTEST=1."
            )
        url = self.base_url + path
        if query:
            params = {
                k: (str(v).lower() if isinstance(v, bool) else v)
                for k, v in query.items()
                if (v not in (None, "") if omit_empty_query else v is not None)
            }
            if params:
                url += "?" + urllib.parse.urlencode(params)
        method_up = method.upper()
        data = None if body is None else json.dumps(body).encode("utf-8")
        req = urllib.request.Request(url, data=data, method=method_up)
        req.add_header("Accept", accept)
        from hermes_cli.observability.request_tracing import traceparent
        parent = traceparent()
        if parent:
            req.add_header("traceparent", parent)
        if data is not None:
            req.add_header("Content-Type", "application/json")
        token = self._auth_token()
        if token:
            req.add_header("Authorization", f"Bearer {token}")
        if method_up in ("POST", "PATCH"):
            from gateway.session_context import bound_session_env, get_session_env, session_context_engaged

            actor_sid = (bound_session_env("HERMES_SESSION_ID") if session_context_engaged()
                         else get_session_env("HERMES_SESSION_ID"))
            if actor_sid:
                # Advisory provenance for self-notice suppression, never authority.
                req.add_header("X-Hermes-Session-ID", actor_sid)
        for name, value in self._worker_provenance_headers().items():
            req.add_header(name, value)
        for name, value in (extra_headers or {}).items():
            req.add_header(name, value)
        try:
            from persistence.core.read_budget import budget_active, remaining_timeout

            request_timeout = remaining_timeout(timeout or self._request_timeout())
            if budget_active():
                from persistence.core.deadline_http import open_url

                return open_url(req, timeout=request_timeout)
            return urllib.request.urlopen(req, timeout=request_timeout)
        except urllib.error.HTTPError as exc:
            if pass_304 and exc.code == 304:
                return None
            raw = exc.read().decode("utf-8", "replace") if exc.fp else str(exc.reason)
            raise self._make_error(
                f"HTTP {exc.code} {method} {path}: {raw[:300]}",
                status=exc.code,
                detail=_decode_json_error_detail(raw),
            ) from exc
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            raise self._make_error(f"{method} {path} failed: {exc}") from exc

    def _raw_request(
        self,
        method: str,
        path: str,
        *,
        query: Optional[Mapping[str, Any]] = None,
        body: Any = None,
        extra_headers: Optional[Mapping[str, str]] = None,
        omit_empty_query: bool = True,
        pass_304: bool = False,
        on_response_headers: Any = None,
    ) -> Any:
        test_client = None if pass_304 else _get_test_client_override()
        if test_client is not None:
            params = {
                k: (str(v).lower() if isinstance(v, bool) else v)
                for k, v in (query or {}).items()
                if (v not in (None, "") if omit_empty_query else v is not None)
            }
            from hermes_cli.observability.request_tracing import traceparent
            parent = traceparent()
            merged_headers = {**self._worker_provenance_headers(), **(extra_headers or {})}
            if parent:
                merged_headers["traceparent"] = parent
            try:
                resp = test_client.request(method, path, params=params or None, json=body, headers=merged_headers or None)
            except Exception as exc:
                raise self._make_error(f"{method} {path} failed: {exc}") from exc
            raw = resp.text
            if resp.status_code >= 400:
                raise self._make_error(
                    f"HTTP {resp.status_code} {method} {path}: {raw[:300]}",
                    status=resp.status_code,
                    detail=_decode_json_error_detail(raw),
                )
            if not raw.strip():
                return {}
            try:
                return json.loads(raw)
            except ValueError as exc:
                raise self._make_error(f"{method} {path}: non-JSON response") from exc
        resp = self._open(
            method,
            path,
            query=query,
            body=body,
            extra_headers=extra_headers,
            omit_empty_query=omit_empty_query,
            pass_304=pass_304,
        )
        if resp is None:
            return _NOT_MODIFIED
        try:
            with resp:
                raw = resp.read().decode("utf-8")
                resp_headers = getattr(resp, "headers", None)
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            raise self._make_error(f"{method} {path} failed reading response: {exc}") from exc
        if not raw.strip():
            return {}
        try:
            parsed = json.loads(raw)
        except ValueError as exc:
            raise self._make_error(f"{method} {path}: non-JSON response") from exc
        if on_response_headers is not None:
            on_response_headers(resp_headers, parsed)
        return parsed

    def get_card_detail(self, card_id: str) -> dict[str, Any]:
        """Full Aurora card envelope (``card``, ``runs``, ``comments``, ``events``, ``dependencies``)."""
        out = self._call("GET", f"/v1/cards/{_q(card_id)}")
        return out if isinstance(out, dict) else {"card": out}

    def schedule_card(
        self, *, lane: str, card_kind: str, title: str, body: str = "",
        repo: Optional[str] = None, touch_paths: Optional[list[str]] = None,
        priority: int = 500, depends_on: Optional[list[str]] = None,
        created_by: str = "agent", idempotency_key: Optional[str] = None,
        confirm_distinct_from: Optional[list[str]] = None,
        coalesce_comment: Optional[str] = None,
        required_capabilities: Optional[list[str]] = None,
    ) -> dict[str, Any]:
        """Typed intake; preserve the created=False receipt when an active subject coalesces."""
        paths = list(touch_paths or [])
        if card_kind not in ("code", "ops", "incident", "research"):
            raise ValueError("card_kind must be code, ops, incident, or research")
        if not lane.strip() or not title.strip():
            raise ValueError("lane and title are required")
        if len(paths) > 5 or (card_kind == "code" and (not repo or not paths)):
            raise ValueError("code intake requires repo and 1..5 leaf touch_paths")
        if any(not p or p.startswith("/") or p.endswith("/") or "\\" in p
               or any(c in p for c in "*?[]") or any(x in ("", ".", "..") for x in p.split("/"))
               for p in paths):
            raise ValueError("touch_paths must be repository-relative leaf files, not directories or globs")
        payload = dict(lane=lane, card_kind=card_kind, title=title, body=body,
                       repo=repo, touch_paths=paths, priority=priority,
                       depends_on=list(depends_on or []), created_by=created_by,
                       idempotency_key=idempotency_key,
                       confirm_distinct_from=list(confirm_distinct_from or []),
                       coalesce_comment=coalesce_comment)
        if required_capabilities is not None:
            payload["required_capabilities"] = list(required_capabilities)
        try:
            out = self._call("POST", "/v1/intake/cards", body=payload)
        except ControlPlaneError as exc:
            # Only pre-intake loopback fixtures may use the old writer. Never bypass
            # admission on a deployed CP or retry conflicts/validation/unknown outcomes.
            host = urllib.parse.urlsplit(self.base_url).hostname
            if required_capabilities or host not in ("localhost", "127.0.0.1", "::1") or exc.status not in (404, 405):
                raise
            out = self._call("POST", "/v1/cards", body=payload)
        self._invalidate_cache()
        if isinstance(out, dict) and isinstance(out.get("card"), dict):
            return out
        return {"created": True, "card": out if isinstance(out, dict) else {}}

    def create_card_envelope(self, payload: Mapping[str, Any]) -> dict[str, Any]:
        out = self._call("POST", "/v1/cards", body=dict(payload))
        self._invalidate_cache()
        if isinstance(out, dict) and isinstance(out.get("card"), dict):
            return out
        return {"created": True, "card": out if isinstance(out, dict) else {}}

    def update_card(self, card_id: str, payload: Mapping[str, Any]) -> dict[str, Any]:
        res = self._call("PATCH", f"/v1/cards/{_q(card_id)}", body=dict(payload))
        self._invalidate_cache(card_id)
        return res

    def patch_card(self, card_id: str, fields: Mapping[str, Any], *,
                   actor: Optional[str] = None) -> dict[str, Any]:
        body = dict(fields)
        if actor and "actor" not in body:
            body["actor"] = actor
        return self.update_card(card_id, body)

    def add_comment(
        self,
        card_id: str,
        body: str,
        *,
        author: str = "user",
        idempotency_key: Optional[str] = None,
        expected_version: Optional[int] = None,
        author_kind: Optional[str] = None,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {"author": author, "body": body}
        if author_kind is not None:
            payload["author_kind"] = author_kind
        if idempotency_key is not None:
            payload["idempotency_key"] = idempotency_key
        if expected_version is not None:
            payload["expected_version"] = expected_version
        res = self._call("POST", f"/v1/cards/{_q(card_id)}/comments", body=payload)
        self._invalidate_cache(card_id)
        return res

    def comment(self, card_id: str, body: str, *, author: str = "user",
                author_kind: Optional[str] = None) -> dict[str, Any]:
        return self.add_comment(card_id, body, author=author, author_kind=author_kind)

    def add_dependency(self, waiting_card_id: str, prerequisite_card_id: str) -> dict[str, Any]:
        """Record that ``waiting_card_id`` depends on ``prerequisite_card_id`` completing first."""
        res = self._call(
            "POST",
            f"/v1/cards/{_q(waiting_card_id)}/dependencies",
            body={"child_id": prerequisite_card_id},
        )
        self._invalidate_cache(waiting_card_id)
        self._invalidate_cache(prerequisite_card_id)
        return res

    def remove_dependency(
        self, waiting_card_id: str, prerequisite_card_id: str, *,
        justification: str | None = None,
        touch_paths: Mapping[str, list[str]] | None = None,
        expected_versions: Mapping[str, int] | None = None,
    ) -> dict[str, Any]:
        """Forward explicit CP TouchJustification evidence; never infer graph authority."""
        payload = {k: v for k, v in {
            "justification": justification, "touch_paths": touch_paths,
            "expected_versions": expected_versions,
        }.items() if v is not None}
        res = self._call(
            "DELETE",
            f"/v1/cards/{_q(waiting_card_id)}/dependencies/{_q(prerequisite_card_id)}",
            **({"body": payload} if payload else {}),
        )
        self._invalidate_cache(waiting_card_id)
        self._invalidate_cache(prerequisite_card_id)
        return res

    def list_attachments(self, card_id: str) -> list[dict[str, Any]]:
        out = self._call("GET", f"/v1/cards/{_q(card_id)}/attachments")
        if isinstance(out, dict):
            items = out.get("attachments", out.get("data"))
        else:
            items = out
        return list(items or [])

    def upload_attachment(self, card_id: str, payload: Mapping[str, Any]) -> dict[str, Any]:
        res = self._call("POST", f"/v1/cards/{_q(card_id)}/attachments", body=dict(payload))
        self._invalidate_cache(card_id)
        return res

    def create_hold(self, card_id: str, payload: Mapping[str, Any]) -> dict[str, Any]:
        res = self._call("POST", f"/v1/cards/{_q(card_id)}/holds", body=dict(payload))
        self._invalidate_cache(card_id)
        return res if isinstance(res, dict) else {"card": res}

    def create_wait(self, card_id: str, payload: Mapping[str, Any]) -> dict[str, Any]:
        res = self._call("POST", f"/v1/cards/{_q(card_id)}/waits", body=dict(payload))
        self._invalidate_cache(card_id)
        return res if isinstance(res, dict) else {"card": res}

    def _lease_post(self, run_id: str, verb: str, body: Mapping[str, Any]) -> dict[str, Any]:
        if verb in ("complete", "block"):
            from hermes_cli.worker_child_settlement import child_settlement
            bridged = child_settlement(
                self.base_url, run_id, verb,
                {k: v for k, v in body.items() if v is not None},
            )
            if bridged is not None:
                self._invalidate_cache()
                return bridged
        res = self._call(
            "POST",
            f"/v1/leases/{_q(run_id)}/{verb}",
            body={k: v for k, v in body.items() if v is not None},
        )
        if verb != "heartbeat":
            self._invalidate_cache()
        return res

    def lease_heartbeat(self, run_id: str, lease_token: str, *, worker_id: Optional[str] = None,
                        lease_ttl_seconds: Optional[int] = None,
                        session_id: Optional[str] = None, phase: Optional[str] = None,
                        phase_detail: Optional[str] = None) -> dict[str, Any]:
        return self._lease_post(
            run_id,
            "heartbeat",
            {
                "lease_token": lease_token,
                "worker_id": worker_id,
                "lease_ttl_seconds": lease_ttl_seconds,
                "session_id": session_id,
                "phase": phase,
                "phase_detail": phase_detail if phase is not None else None,
            },
        )

    def lease_complete(self, run_id: str, lease_token: str, *, summary: Optional[str] = None,
                       result: Optional[str] = None, next_status: str = "done",
                       metadata: Optional[dict[str, Any]] = None,
                       session_id: Optional[str] = None,
                       completion: Optional[dict[str, Any]] = None,
                       exit_envelope: Optional[dict[str, Any]] = None,
                       completion_outcome: Optional[str] = None) -> dict[str, Any]:
        body = build_lease_complete_body(
            lease_token,
            summary=summary,
            result=result,
            next_status=next_status,
            metadata=metadata,
            session_id=session_id,
            completion=completion,
            exit_envelope=exit_envelope,
            completion_outcome=completion_outcome,
        )
        return self._lease_post(run_id, "complete", body)

    def lease_block(self, run_id: str, lease_token: str, *, block_kind: str = "human",
                    question: str = "Blocked", choices: Optional[list[dict[str, Any]]] = None,
                    human_request: Optional[dict[str, Any]] = None,
                    session_id: Optional[str] = None,
                    clear_authority: Optional[str] = None) -> dict[str, Any]:
        body: dict[str, Any] = {
            "lease_token": lease_token,
            "block_kind": block_kind,
            "question": question,
            "choices": list(choices or []),
            "human_request": human_request,
            "session_id": session_id or None,
        }
        if clear_authority:
            body["clear_authority"] = clear_authority
        return self._lease_post(run_id, "block", body)

    def lease_release(
        self,
        run_id: str,
        lease_token: str,
        *,
        reason: Optional[str] = None,
        outcome: str = "released",
    ) -> dict[str, Any]:
        return self._lease_post(
            run_id,
            "release",
            {"lease_token": lease_token, "reason": reason, "outcome": outcome},
        )


class ControlPlaneClient(_BaseAuroraClient):
    def __init__(self, base_url: Optional[str] = None, *, token: Optional[str] = None,
                 timeout: Optional[float] = None, env: Optional[Mapping[str, str]] = None) -> None:
        self._env = env
        self.base_url = (
            base_url or (configured_url() if env is None else configured_url(env=env))
        ).rstrip("/")
        if not self.base_url:
            raise ControlPlaneError("control_plane.url is not configured")
        self.token = token if token is not None else (configured_token() if env is None else configured_token(env=env))
        self._explicit_timeout = timeout
        self.timeout = 15.0 if timeout is None else timeout

    def _open(self, method: str, path: str, *, timeout: Optional[float] = None, **kwargs):
        # Physical publication can wait on two independent 25s CP lock fences.
        # The old 15s socket timeout abandoned an otherwise valid commit, turning
        # contention into an unknown save outcome. Keep this single attempt
        # bounded, leave other routes alone, and honor caller-selected deadlines.
        if (timeout is None and self._explicit_timeout is None and method.upper() == "POST"
                and path == "/v1/coordination/runtime/transcript/edit/replace"):
            timeout = 75.0
        return super()._open(method, path, timeout=timeout, **kwargs)

    def _auth_token(self) -> Optional[str]:
        return self.token

    def _request_timeout(self) -> float:
        return self.timeout

    def _call(
        self,
        method: str,
        path: str,
        *,
        query: Optional[Mapping[str, Any]] = None,
        body: Any = None,
    ) -> Any:
        return self.request(method, path, query=query, body=body)

    # -- transport ---------------------------------------------------------------------------
    def request(self, method: str, path: str, *, query: Optional[Mapping[str, Any]] = None,
                body: Any = None, headers: Optional[Mapping[str, str]] = None) -> Any:
        kwargs: dict[str, Any] = {"extra_headers": headers} if headers is not None else {}
        return self._raw_request(method, path, query=query, body=body, omit_empty_query=True, **kwargs)

    def _request(
        self,
        method: str,
        path: str,
        *,
        query: Optional[Mapping[str, Any]] = None,
        body: Any = None,
        publisher_token: Optional[str] = None,
    ) -> dict[str, Any]:
        if publisher_token:
            out = self._raw_request(
                method,
                path,
                query=query,
                body=body,
                extra_headers={"X-Hermes-Publisher-Token": publisher_token},
                omit_empty_query=True,
            )
        else:
            out = self.request(method, path, query=query, body=body)
        return out if isinstance(out, dict) else {"data": out}

    def get_blob(self, blob_id: str, *, max_bytes: Optional[int] = None) -> tuple[bytes, str]:
        """Fetch raw bytes and Content-Type for a blob stored at ``/v1/blobs/{blob_id}``.

        When *max_bytes* is set, reads at most ``max_bytes + 1`` bytes so callers can
        detect and reject oversized payloads without buffering unbounded responses.
        """
        path = f"/v1/blobs/{_q(blob_id)}"
        read_limit = (max_bytes + 1) if max_bytes is not None and max_bytes >= 0 else None
        test_client = _get_test_client_override()
        if test_client is not None:
            try:
                resp = test_client.request("GET", path, headers=self._worker_provenance_headers() or None)
            except Exception as exc:
                raise ControlPlaneError(f"GET {path} failed: {exc}") from exc
            if resp.status_code >= 400:
                raw = resp.text
                raise ControlPlaneError(
                    f"HTTP {resp.status_code} GET {path}: {raw[:300]}",
                    status=resp.status_code,
                    detail=_decode_json_error_detail(raw),
                )
            ct = str(resp.headers.get("content-type") or "application/octet-stream")
            raw_content = bytes(resp.content)
            return (raw_content[:read_limit] if read_limit is not None else raw_content), ct
        with self._open("GET", path, accept="*/*") as resp:
            raw_bytes = resp.read(read_limit) if read_limit is not None else resp.read()
            ct = str(resp.headers.get("Content-Type") or "application/octet-stream")
        return raw_bytes, ct

    # -- cards -------------------------------------------------------------------------------
    def list_cards(self, *, status: Optional[str] = None, lane: Optional[str] = None,
                   tenant: Optional[str] = None, session: Optional[str] = None,
                   owning_session_id: Optional[str] = None, include_archived: bool = False,
                   include_terminal: bool = False, limit: Optional[int] = None) -> list[dict[str, Any]]:
        out = self.request("GET", "/v1/cards", query={
            "status": status, "lane": lane, "tenant": tenant,
            "session": session, "owning_session_id": owning_session_id,
            "include_archived": "1" if include_archived else None,
            "include_terminal": "true" if include_terminal else None,
            "limit": limit})
        cards = out.get("cards", out) if isinstance(out, dict) else out
        return list(cards or [])

    def get_card(self, card_id: str) -> dict[str, Any]:
        return _unwrap_card(self.request("GET", f"/v1/cards/{_q(card_id)}"))

    def create_card(self, payload: Mapping[str, Any]) -> dict[str, Any]:
        return _unwrap_card(self.request("POST", "/v1/cards", body=dict(payload)))

    def card_action(self, card_id: str, action: str, *, actor: str = "user",
                    note: Optional[str] = None, **extra: Any) -> dict[str, Any]:
        if action not in CARD_ACTIONS:
            raise ValueError(f"unsupported card action {action!r}; expected one of {sorted(CARD_ACTIONS)}")
        body: dict[str, Any] = {"actor": actor, **{k: v for k, v in extra.items() if v is not None}}
        if note:
            body["note"] = note
        return self.request("POST", f"/v1/cards/{_q(card_id)}/{action}", body=body)

    # -- drawer state ------------------------------------------------------------------------
    def state(self, *, session: Optional[str] = None) -> dict[str, Any]:
        return self.request("GET", "/v1/state", query={"session": session})

    def state_action(self, action: str, card_id: str, *, actor: str = "user",
                     note: Optional[str] = None) -> dict[str, Any]:
        return self.request("POST", "/v1/state/actions",
                            body={"action": action, "card_id": card_id, "actor": actor, "note": note})

    def stream_state(self, *, last_event_id: Optional[str] = None,
                     timeout: Optional[float] = None) -> Iterator[dict[str, Any]]:
        """Yield parsed SSE events (``{"event", "id", "data"}``) from ``GET /v1/state/stream``.

        Aurora sends one ``snapshot`` frame (the ``/v1/state`` body) and then ``delta`` frames
        (``{seq, event_type, entity_type, card_id, card, session, payload}``); ``id`` is the cursor.
        """
        resp = self._open("GET", "/v1/state/stream", accept="text/event-stream", timeout=timeout,
                          extra_headers={"Last-Event-ID": last_event_id} if last_event_id else None)
        with resp:
            yield from parse_sse(line.decode("utf-8") for line in resp)

    # -- session events ----------------------------------------------------------------------
    def session_events(self, session_id: str, *, after: int = 0) -> list[dict[str, Any]]:
        out = self.request("GET", f"/v1/sessions/{_q(session_id)}/events", query={"after": after or None})
        events = out.get("events", out) if isinstance(out, dict) else out
        return list(events or [])


def parse_sse(lines) -> Iterator[dict[str, Any]]:
    """Minimal ``text/event-stream`` parser; ``data`` is JSON-decoded when it parses."""
    event: dict[str, Any] = {}
    data: list[str] = []
    for raw in lines:
        line = raw.rstrip("\r\n")
        if not line:
            if data:
                text = "\n".join(data)
                try:
                    event["data"] = json.loads(text)
                except ValueError:
                    event["data"] = text
                event.setdefault("event", "message")
                yield event
            event, data = {}, []
            continue
        if line.startswith(":"):
            continue
        field, _, value = line.partition(":")
        value = value.removeprefix(" ")
        if field == "data":
            data.append(value)
        elif field in ("event", "id"):
            event[field] = value