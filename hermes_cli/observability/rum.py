"""Bounded operator-local Desktop RUM; no persistence or outbound telemetry."""
from __future__ import annotations

from collections import Counter
from threading import Lock
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field

from hermes_cli.observability.http_metrics import BUCKETS

ACTION_NAME = "hermes_desktop_action_duration_seconds"
RECONNECT_NAME = "hermes_desktop_sse_reconnects_total"
ERROR_NAME = "hermes_desktop_ui_errors_total"
MAX_BODY_BYTES = 16384


class _Event(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class Action(_Event):
    type: Literal["action"]
    action: Literal["session_switch", "board_load", "prompt_submit", "cold_boot"]
    duration_seconds: Annotated[float, Field(ge=0, le=3600, allow_inf_nan=False)]


class Reconnect(_Event):
    type: Literal["sse_reconnect"]
    reason: Literal["http_error", "missing_body", "eof", "transport_error"]


class UIError(_Event):
    type: Literal["ui_error"]
    kind: Literal["unhandled_rejection", "react_error_boundary", "rpc_timeout", "ssh_drop"]


class Batch(_Event):
    events: Annotated[list[Annotated[Action | Reconnect | UIError, Field(discriminator="type")]],
                      Field(min_length=1, max_length=100)]


class RumMetrics:
    """Closed label domains and one lock for atomic batch observation/scrape."""

    def __init__(self):
        self._lock = Lock()
        self._actions: dict[str, tuple[list[int], float, int]] = {}
        self._reconnects: Counter[str] = Counter()
        self._errors: Counter[str] = Counter()

    def observe(self, batch: Batch) -> None:
        with self._lock:
            for event in batch.events:
                if isinstance(event, Action):
                    buckets, total, count = self._actions.get(event.action, ([0] * len(BUCKETS), 0.0, 0))
                    for index, bound in enumerate(BUCKETS):
                        buckets[index] += int(event.duration_seconds <= bound)
                    self._actions[event.action] = buckets, total + event.duration_seconds, count + 1
                elif isinstance(event, Reconnect):
                    self._reconnects[event.reason] += 1
                else:
                    self._errors[event.kind] += 1

    def render(self) -> str:
        with self._lock:
            lines = [f"# HELP {ACTION_NAME} Desktop action duration in seconds.",
                     f"# TYPE {ACTION_NAME} histogram"]
            for action, (buckets, total, count) in sorted(self._actions.items()):
                labels = f'action="{action}"'
                for bound, value in zip(BUCKETS, buckets):
                    lines.append(f'{ACTION_NAME}_bucket{{{labels},le="{bound:g}"}} {value}')
                lines.extend((f'{ACTION_NAME}_bucket{{{labels},le="+Inf"}} {count}',
                              f'{ACTION_NAME}_sum{{{labels}}} {total}',
                              f'{ACTION_NAME}_count{{{labels}}} {count}'))
            for name, label, counts in ((RECONNECT_NAME, "reason", self._reconnects),
                                        (ERROR_NAME, "kind", self._errors)):
                lines.extend((f"# HELP {name} Desktop client events.", f"# TYPE {name} counter"))
                lines.extend(f'{name}{{{label}="{value}"}} {count}' for value, count in sorted(counts.items()))
        return "\n".join(lines) + "\n"


RUM_METRICS = RumMetrics()
