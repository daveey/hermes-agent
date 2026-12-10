"""Raw local tracing, deliberately separate from capped/redacted plugin hook payloads.

Construct under the owning profile scope; open only while the agent owns a turn.
A failed writer is disabled for this agent, never retried after a partial append.
"""
from __future__ import annotations

import base64
from contextvars import ContextVar
from dataclasses import asdict, is_dataclass
import logging
import os
from pathlib import Path
from threading import RLock
from types import SimpleNamespace
from typing import Any

from agent.calltrace import Trace, trace_dir
from agent.delegation_context import owned_kanban_task
from agent.runtime_cwd import scope_terminal_cwd
from agent.secret_scope import serves_routed_profile
from hermes_constants import get_hermes_home
from utils import is_truthy_value

logger = logging.getLogger(__name__)
_scope: ContextVar[tuple[Any, Any] | None] = ContextVar("calltrace_scope", default=None)


def _json_value(value: Any) -> Any:
    """Preserve JSON and encode binary SDK carriers as their base64 wire strings.

    Bedrock images and sealed reasoning use bytes before boto3 serialization;
    encode only the observer's copy, never the values sent to the SDK.
    """
    if value is None or isinstance(value, (str, bool, int, float)):
        return value
    if isinstance(value, (bytes, bytearray)):
        return base64.b64encode(value).decode("ascii")
    if isinstance(value, dict):
        return {key: _json_value(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_json_value(item) for item in value]
    if hasattr(value, "model_dump"):
        return _json_value(value.model_dump(mode="json"))
    if is_dataclass(value) and not isinstance(value, type):
        return _json_value(asdict(value))
    if isinstance(value, SimpleNamespace):
        return _json_value(vars(value))
    raise TypeError("calltrace requires JSON or a serializable provider model")


class AgentTrace:
    """One agent's profile-bound, lazy writer; session changes reopen the right store."""

    def __init__(self, home: Path, working_dir: Path):
        self.home, self.working_dir = home, working_dir
        self.writer: Trace | None = None
        self.session_id: str | None = None
        self.disabled = False
        self.lock = RLock()

    def _write(self, agent: Any, method: str, *args: Any, **kwargs: Any) -> Any:
        if self.disabled or getattr(agent, "_persist_disabled", False):
            return None
        try:
            session_id = agent.session_id
            if not session_id:
                return None
            with self.lock:
                if self.disabled:
                    return None
                if self.writer is None or self.session_id != session_id:
                    directory = trace_dir(self.home / "sessions" / session_id,
                                          home=self.home, working_dir=self.working_dir)
                    self.writer = Trace(directory)
                    self.session_id = session_id
                return getattr(self.writer, method)(*args, **kwargs)
        except Exception as exc:  # health: allow BLE001 -- optional raw trace must never abort a turn
            self.disable(exc)
            return None

    def disable(self, exc: Exception) -> None:
        self.disabled = True
        # Neither exception text nor traceback: serialization errors can quote raw payloads.
        logger.warning("Calltrace disabled after %s; agent execution continues", type(exc).__name__)

    def request(self, agent: Any, payload: dict, turn: Any) -> int | None:
        try:
            body = {key: value for key, value in payload.items()
                    if key not in {"timeout", "http_client", "extra_headers", "extra_query",
                                   "_moa_prepared_request", "__bedrock_region__", "__bedrock_converse__"}}
            extra = body.pop("extra_body", None)
            if isinstance(extra, dict):
                body.update(extra)
            return self._write(agent, "record_request", _json_value(body), turn=turn)
        except Exception as exc:  # health: allow BLE001 -- serialization is optional observer work
            self.disable(exc)
            return None

    def response(self, agent: Any, n: int, elapsed: float, response: Any = None,
                 error: BaseException | None = None) -> None:
        try:
            raw = _json_value(response) if response is not None else {}
            output = raw.get("output", raw.get("content", raw.get("choices", [])))
            if not isinstance(output, list):
                output = [output]
            self._write(agent, "record_response", n, ok=error is None,
                        status=getattr(error, "status_code", None) if error is not None else 200,
                        latency_s=elapsed, output=output, usage=raw.get("usage"),
                        error={"type": type(error).__name__, "message": str(error)} if error is not None else None)
        except Exception as exc:  # health: allow BLE001 -- serialization is optional observer work
            self.disable(exc)


def configure(agent: Any, config: dict) -> None:
    """Bind the profile and workspace now; do no trace I/O until a leased turn."""
    section = config.get("agent") or {}
    agent._calltrace = None
    # Process-wide worker identity and overrides belong only to the launch
    # profile, never a routed sibling in a multiplexing gateway.
    routed = serves_routed_profile()
    setting = section.get("calltrace")
    enabled = bool(owned_kanban_task()) and not routed if setting is None else is_truthy_value(setting)
    override = None if routed else os.environ.get("HERMES_CALLTRACE")  # health: allow HX002 -- explicit freehand-calltrace spec process opt-out/opt-in
    if override in {"0", "1"}:
        enabled = override == "1"
    if enabled:
        try:
            agent._calltrace = AgentTrace(get_hermes_home().resolve(), Path(
                getattr(agent, "session_cwd", None) or scope_terminal_cwd() or Path.cwd()).resolve())
        except Exception as exc:  # health: allow BLE001 -- optional tracing cannot prevent agent construction
            logger.warning("Calltrace disabled after %s; agent execution continues", type(exc).__name__)


def call(agent: Any, payload: dict, callback: Any, *, turn: Any) -> Any:
    """Bind only main-agent dispatch, including workers' inherited context, not auxiliary calls."""
    trace = getattr(agent, "_calltrace", None)
    if trace is None or trace.disabled or getattr(agent, "_persist_disabled", False):
        return callback(payload)
    # An abandoned worker may finish after session rotation: its response belongs to
    # the session that sent the request, not the mutable agent's current session.
    bound = SimpleNamespace(session_id=agent.session_id, _calltrace=trace, _persist_disabled=False)
    token = _scope.set((bound, turn))
    try:
        return callback(payload)
    finally:
        _scope.reset(token)


def edit(agent: Any, before: list, after: list, *, when: str) -> None:
    """Observe a committed prune without exposing its originals to plugin/model hooks."""
    trace = getattr(agent, "_calltrace", None)
    if trace is not None and not trace.disabled:
        try:
            trace._write(agent, "record_edit", _json_value(before), _json_value(after),
                         turn=getattr(agent, "_current_turn_id", None), when=when)
        except Exception as exc:  # health: allow BLE001 -- optional prune observer must fail open
            trace.disable(exc)
