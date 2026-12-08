"""Provider-send boundaries: internal reconnects are attempts, not successful logical calls."""
from __future__ import annotations

import time
from typing import Any

from agent.calltrace_hooks.recorder import _json_value, _scope


class Attempt:
    def __init__(self, scope: tuple, payload: dict):
        self.agent, self.turn = scope
        self.trace = self.agent._calltrace
        self.n = self.trace.request(self.agent, payload, self.turn)
        self.started = time.monotonic()
        self.done = False

    def finish(self, response: Any = None, error: BaseException | None = None) -> None:
        if self.done:
            return
        self.done = True
        if self.n is not None:
            self.trace.response(self.agent, self.n, time.monotonic() - self.started,
                                response=response, error=error)


class _Stream:
    """Transparent synchronous stream observer; never consumes an extra provider event.

    Raw output events are JSON items, retaining opaque reasoning and provider fields.
    Closing a nonterminal stream is a failed attempt, not a synthetic successful reply.
    """

    def __init__(self, raw: Any, attempt: Attempt):
        self.raw, self.attempt = raw, attempt
        self.iterator = iter(raw)
        self.output: list = []
        self.usage: Any = None
        self._anthropic_usage: dict = {}
        self.terminal = False
        self.final: Any = None

    def __getattr__(self, name: str) -> Any:
        return getattr(self.raw, name)

    def __iter__(self):
        return self

    def _observe(self, chunk: Any) -> None:
        if self.attempt.trace.disabled:
            return
        try:
            item = _json_value(chunk)
            self.output.append(item)
            if not isinstance(item, dict):
                return
            self.usage = item.get("usage") or self.usage
            # ConverseStream reports token/cache accounting after messageStop.
            metadata = item.get("metadata")
            if isinstance(metadata, dict):
                self.usage = metadata.get("usage") or self.usage
            event = item.get("type")
            if event in {"message_start", "message_delta", "message_stop"}:
                # Anthropic deltas contain partial cumulative usage, not increments.
                # SDK models fill omitted fields with None; keep earlier accounting.
                message = item.get("message")
                usage = message.get("usage") if isinstance(message, dict) else item.get("usage")
                if isinstance(usage, dict):
                    self._anthropic_usage.update({key: value for key, value in usage.items() if value is not None})
                self.usage = self._anthropic_usage or self.usage
            if event in {"response.completed", "response.failed", "response.incomplete"}:
                self.final = item.get("response")
                self.terminal = True
            if event == "message_stop" or any(choice.get("finish_reason") for choice in item.get("choices", [])):
                self.terminal = True
            if item.get("lastOne") in (True, 1, "true") or "messageStop" in item:
                self.terminal = True
        except Exception as exc:  # health: allow BLE001 -- raw stream observation must never affect consumption
            self.attempt.trace.disable(exc)

    def _finish(self, error: BaseException | None = None) -> None:
        if self.attempt.done:
            return
        response = {"output": self.output, "usage": self.usage,
                    **(self.final if isinstance(self.final, dict) else {})}
        if error is None and not self.terminal:
            error = InterruptedError("Provider stream closed without a terminal event")
        if error is None and isinstance(self.final, dict) and self.final.get("status") == "failed":
            error = RuntimeError(str(self.final.get("error") or "Provider response failed"))
        self.attempt.finish(response, error)

    def __next__(self):
        try:
            chunk = next(self.iterator)
        except StopIteration:
            self._finish()
            raise
        except BaseException as exc:
            self._finish(exc)
            raise
        self._observe(chunk)
        return chunk

    def close(self) -> None:
        try:
            close = getattr(self.raw, "close", None)
            if callable(close):
                close()
        except BaseException as exc:
            self._finish(exc)
            raise
        finally:
            self._finish()


def send(payload: dict, callback: Any, *, streaming: bool = False) -> Any:
    """Run precisely one provider send under the main-agent scope, when enabled."""
    scope = _scope.get()
    if scope is None or scope[0]._calltrace.disabled or getattr(scope[0], "_persist_disabled", False):
        return callback()
    attempt = Attempt(scope, payload)
    try:
        response = callback()
    except BaseException as exc:
        attempt.finish(error=exc)
        raise
    if streaming and not (hasattr(response, "choices") or hasattr(response, "output")):
        try:
            return _Stream(response, attempt)
        except Exception as exc:  # health: allow BLE001 -- observer setup cannot replace a provider result
            attempt.trace.disable(exc)
            return response
    attempt.finish(response)
    return response
