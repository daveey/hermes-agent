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

URL_ENV = "HERMES_CONTROL_PLANE_URL"
URL_ENVS = aurora_env.URL_ENV_KEYS
TOKEN_ENV = "HERMES_CONTROL_PLANE_TOKEN"
TOKEN_ENVS = aurora_env.TOKEN_ENV_KEYS
CARD_ACTIONS = frozenset({"release", "archive", "unblock", "complete", "block", "reclaim"})
OPERATOR_ACTIONS = ("release", "archive")  # always offered, whatever the card's status
_COMPLETION_OUTCOME_VALUES = ("passed", "failed", "partial", "unverified")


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
                   env: Optional[Mapping[str, str]] = None) -> str:
    """The Aurora base URL, or ``""`` when the control plane is not configured (env beats config)."""
    src = os.environ if env is None else env
    url = aurora_env.resolve_cp_url(src, keys=URL_ENVS, read_file=False)
    if not url:
        url = str(_section(config).get("url") or "").strip().rstrip("/")
    return url


def configured_token(config: Optional[Mapping[str, Any]] = None,
                     env: Optional[Mapping[str, str]] = None) -> Optional[str]:
    """Bearer token from control-plane token envs or the env var named by ``control_plane.token_env``."""
    src = os.environ if env is None else env
    token = aurora_env.resolve_cp_token(src, keys=TOKEN_ENVS, read_file=False)
    if not token:
        name = str(_section(config).get("token_env") or "").strip()
        token = str(src.get(name) or "").strip() if name else ""
    return token or None


def _q(value: str) -> str:
    return urllib.parse.quote(str(value), safe="")


class ControlPlaneClient:
    def __init__(self, base_url: Optional[str] = None, *, token: Optional[str] = None,
                 timeout: float = 15.0) -> None:
        self.base_url = (base_url or configured_url()).rstrip("/")
        if not self.base_url:
            raise ControlPlaneError("control_plane.url is not configured")
        self.token = token if token is not None else configured_token()
        self.timeout = timeout

    # -- transport ---------------------------------------------------------------------------
    def _open(self, method: str, path: str, *, query: Optional[Mapping[str, Any]] = None,
              body: Any = None, accept: str = "application/json", timeout: Optional[float] = None,
              extra_headers: Optional[Mapping[str, str]] = None):
        url = self.base_url + path
        params = {k: v for k, v in (query or {}).items() if v not in (None, "")}
        if params:
            url += "?" + urllib.parse.urlencode(params)
        data = None if body is None else json.dumps(body).encode("utf-8")
        req = urllib.request.Request(url, data=data, method=method)
        req.add_header("Accept", accept)
        if data is not None:
            req.add_header("Content-Type", "application/json")
        if self.token:
            req.add_header("Authorization", f"Bearer {self.token}")
        for name, value in (extra_headers or {}).items():
            req.add_header(name, value)
        try:
            return urllib.request.urlopen(req, timeout=timeout or self.timeout)
        except urllib.error.HTTPError as exc:
            raw = exc.read().decode("utf-8", "replace")
            try:
                detail: Any = json.loads(raw)
            except ValueError:
                detail = raw
            raise ControlPlaneError(f"HTTP {exc.code} {method} {path}: {raw[:300]}",
                                    status=exc.code, detail=detail) from exc
        except (urllib.error.URLError, OSError) as exc:
            raise ControlPlaneError(f"{method} {path} failed: {exc}") from exc

    def request(self, method: str, path: str, *, query: Optional[Mapping[str, Any]] = None,
                body: Any = None) -> Any:
        try:
            from hermes_cli import aurora_sessions as _aurora_sessions
            test_client = getattr(_aurora_sessions, "_TEST_CLIENT_OVERRIDE", None)
        except ImportError:
            test_client = None
        if test_client is not None:
            params = {k: v for k, v in (query or {}).items() if v not in (None, "")}
            try:
                resp = test_client.request(method, path, params=params or None, json=body)
            except Exception as exc:
                raise ControlPlaneError(f"{method} {path} failed: {exc}") from exc
            raw = resp.text
            if resp.status_code >= 400:
                try:
                    detail: Any = json.loads(raw)
                except ValueError:
                    detail = raw
                raise ControlPlaneError(f"HTTP {resp.status_code} {method} {path}: {raw[:300]}",
                                        status=resp.status_code, detail=detail)
            if not raw.strip():
                return {}
            try:
                return json.loads(raw)
            except ValueError as exc:
                raise ControlPlaneError(f"{method} {path}: non-JSON response") from exc
        with self._open(method, path, query=query, body=body) as resp:
            raw = resp.read().decode("utf-8")
        if not raw.strip():
            return {}
        try:
            return json.loads(raw)
        except ValueError as exc:
            raise ControlPlaneError(f"{method} {path}: non-JSON response") from exc

    def get_blob(self, blob_id: str, *, max_bytes: Optional[int] = None) -> tuple[bytes, str]:
        """Fetch raw bytes and Content-Type for a blob stored at ``/v1/blobs/{blob_id}``.

        When *max_bytes* is set, reads at most ``max_bytes + 1`` bytes so callers can
        detect and reject oversized payloads without buffering unbounded responses.
        """
        path = f"/v1/blobs/{_q(blob_id)}"
        read_limit = (max_bytes + 1) if max_bytes is not None and max_bytes >= 0 else None
        try:
            from hermes_cli import aurora_sessions as _aurora_sessions
            test_client = getattr(_aurora_sessions, "_TEST_CLIENT_OVERRIDE", None)
        except ImportError:
            test_client = None
        if test_client is not None:
            try:
                resp = test_client.request("GET", path)
            except Exception as exc:
                raise ControlPlaneError(f"GET {path} failed: {exc}") from exc
            if resp.status_code >= 400:
                raw = resp.text
                try:
                    detail: Any = json.loads(raw)
                except ValueError:
                    detail = raw
                raise ControlPlaneError(
                    f"HTTP {resp.status_code} GET {path}: {raw[:300]}",
                    status=resp.status_code,
                    detail=detail,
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

    def get_card_detail(self, card_id: str) -> dict[str, Any]:
        """Full Aurora card envelope (``card``, ``runs``, ``comments``, ``events``, ``dependencies``)."""
        out = self.request("GET", f"/v1/cards/{_q(card_id)}")
        return out if isinstance(out, dict) else {"card": out}

    def create_card(self, payload: Mapping[str, Any]) -> dict[str, Any]:
        return _unwrap_card(self.request("POST", "/v1/cards", body=dict(payload)))

    def patch_card(self, card_id: str, fields: Mapping[str, Any], *,
                   actor: Optional[str] = None) -> dict[str, Any]:
        body = dict(fields)
        if actor and "actor" not in body:
            body["actor"] = actor
        return self.request("PATCH", f"/v1/cards/{_q(card_id)}", body=body)

    def schedule_card(self, card_id: str, payload: Mapping[str, Any]) -> dict[str, Any]:
        return self.request("POST", f"/v1/cards/{_q(card_id)}/schedule", body=dict(payload))

    def comment(self, card_id: str, body: str, *, author: str = "user") -> dict[str, Any]:
        return self.request("POST", f"/v1/cards/{_q(card_id)}/comments", body={"body": body, "author": author})

    def add_dependency(self, waiting_card_id: str, prerequisite_card_id: str) -> dict[str, Any]:
        """Record that ``waiting_card_id`` depends on ``prerequisite_card_id`` completing first."""
        return self.request("POST", f"/v1/cards/{_q(waiting_card_id)}/dependencies",
                            body={"child_id": prerequisite_card_id})

    def remove_dependency(self, waiting_card_id: str, prerequisite_card_id: str) -> dict[str, Any]:
        return self.request("DELETE", f"/v1/cards/{_q(waiting_card_id)}/dependencies/{_q(prerequisite_card_id)}")

    def list_attachments(self, card_id: str) -> list[dict[str, Any]]:
        out = self.request("GET", f"/v1/cards/{_q(card_id)}/attachments")
        items = out.get("attachments", out) if isinstance(out, dict) else out
        return list(items or [])

    def upload_attachment(self, card_id: str, payload: Mapping[str, Any]) -> dict[str, Any]:
        return self.request("POST", f"/v1/cards/{_q(card_id)}/attachments", body=dict(payload))

    def card_action(self, card_id: str, action: str, *, actor: str = "user",
                    note: Optional[str] = None, **extra: Any) -> dict[str, Any]:
        if action not in CARD_ACTIONS:
            raise ValueError(f"unsupported card action {action!r}; expected one of {sorted(CARD_ACTIONS)}")
        body: dict[str, Any] = {"actor": actor, **{k: v for k, v in extra.items() if v is not None}}
        if note:
            body["note"] = note
        return self.request("POST", f"/v1/cards/{_q(card_id)}/{action}", body=body)

    # -- worker leases -----------------------------------------------------------------------
    def lease_heartbeat(self, run_id: str, lease_token: str, *, worker_id: Optional[str] = None,
                        lease_ttl_seconds: Optional[int] = None,
                        session_id: Optional[str] = None, phase: Optional[str] = None,
                        phase_detail: Optional[str] = None) -> dict[str, Any]:
        body = {k: v for k, v in {
            "lease_token": lease_token, "worker_id": worker_id,
            "lease_ttl_seconds": lease_ttl_seconds, "session_id": session_id,
            "phase": phase, "phase_detail": phase_detail if phase is not None else None,
        }.items() if v is not None}
        return self.request("POST", f"/v1/leases/{_q(run_id)}/heartbeat", body=body)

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
        from hermes_cli.worker_child_settlement import child_settlement
        bridged = child_settlement(self.base_url, run_id, "complete", body)
        if bridged is not None:
            return bridged
        return self.request("POST", f"/v1/leases/{_q(run_id)}/complete", body=body)

    def lease_block(self, run_id: str, lease_token: str, *, block_kind: str = "human",
                    question: str = "Blocked", choices: Optional[list[dict[str, Any]]] = None,
                    human_request: Optional[dict[str, Any]] = None,
                    session_id: Optional[str] = None,
                    clear_authority: Optional[str] = None) -> dict[str, Any]:
        body: dict[str, Any] = {
            "lease_token": lease_token, "block_kind": block_kind,
            "question": question, "choices": list(choices or []),
        }
        if human_request is not None:
            body["human_request"] = human_request
        if session_id:
            body["session_id"] = session_id
        if clear_authority:
            body["clear_authority"] = clear_authority
        from hermes_cli.worker_child_settlement import child_settlement
        bridged = child_settlement(self.base_url, run_id, "block", body)
        if bridged is not None:
            return bridged
        return self.request("POST", f"/v1/leases/{_q(run_id)}/block", body=body)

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
