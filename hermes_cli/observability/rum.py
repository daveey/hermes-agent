"""Bounded operator-local Desktop RUM; no persistence or outbound telemetry."""
from __future__ import annotations

from collections import Counter
from threading import Lock
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

from hermes_cli.observability.http_metrics import BUCKETS
from hermes_cli.observability.routes import normalized_route, route_vocabulary

RPC_NAME = "hermes_desktop_http_request_duration_seconds"
PHASE_NAME = "hermes_desktop_throughput_phase_duration_seconds"
ACTION_NAME = "hermes_desktop_action_duration_seconds"
RECONNECT_NAME = "hermes_desktop_sse_reconnects_total"
ERROR_NAME = "hermes_desktop_ui_errors_total"
MAX_BODY_BYTES = 16384


class _Event(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class Action(_Event):
    type: Literal["action"]
    action: Literal["session_switch", "board_load", "prompt_submit", "cold_boot", "lane_deck_load", "session_panel_load"]
    duration_seconds: Annotated[float, Field(ge=0, le=3600, allow_inf_nan=False)]


class RPC(_Event):
    type: Literal["rpc"]
    route: str
    method: str
    duration_seconds: Annotated[float, Field(ge=0, le=3600, allow_inf_nan=False)]

    @field_validator("route")
    @classmethod
    def closed_route(cls, value):
        if normalized_route(value) != value:
            raise ValueError("Expected a closed route label")
        return value

    @field_validator("method")
    @classmethod
    def closed_method(cls, value):
        if value not in route_vocabulary()["methods"]:
            raise ValueError("Expected a closed HTTP method")
        return value


class RPCPhase(_Event):
    type: Literal["rpc_phase"]
    phase: Literal["admission", "ssh_transport", "http_transport", "response_decode", "ipc_roundtrip"]
    duration_seconds: Annotated[float, Field(ge=0, le=3600, allow_inf_nan=False)]


class Reconnect(_Event):
    type: Literal["sse_reconnect"]
    reason: Literal["http_error", "missing_body", "eof", "transport_error"]


class UIError(_Event):
    type: Literal["ui_error"]
    kind: Literal["unhandled_rejection", "react_error_boundary", "rpc_timeout", "ssh_drop"]


class Batch(_Event):
    events: Annotated[list[Annotated[Action | RPC | RPCPhase | Reconnect | UIError, Field(discriminator="type")]],
                      Field(min_length=1, max_length=100)]


class RumMetrics:
    """Closed label domains and one lock for atomic batch observation/scrape."""

    def __init__(self):
        self._lock = Lock()
        self._actions: dict[str, tuple[list[int], float, int]] = {}
        self._rpc: dict[tuple[str, str], tuple[list[int], float, int]] = {}
        self._phases: dict[str, tuple[list[int], float, int]] = {}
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
                elif isinstance(event, RPC):
                    key = (event.route, event.method)
                    buckets, total, count = self._rpc.get(key, ([0] * len(BUCKETS), 0.0, 0))
                    for index, bound in enumerate(BUCKETS):
                        buckets[index] += int(event.duration_seconds <= bound)
                    self._rpc[key] = buckets, total + event.duration_seconds, count + 1
                elif isinstance(event, RPCPhase):
                    buckets, total, count = self._phases.get(event.phase, ([0] * len(BUCKETS), 0.0, 0))
                    for index, bound in enumerate(BUCKETS):
                        buckets[index] += int(event.duration_seconds <= bound)
                    self._phases[event.phase] = buckets, total + event.duration_seconds, count + 1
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
            lines.extend((f"# HELP {RPC_NAME} Desktop HTTP round trip including IPC and SSH queue wait.",
                          f"# TYPE {RPC_NAME} histogram"))
            for (route, method), (buckets, total, count) in sorted(self._rpc.items()):
                labels = f'route="{route}",method="{method}"'
                for bound, value in zip(BUCKETS, buckets):
                    lines.append(f'{RPC_NAME}_bucket{{{labels},le="{bound:g}"}} {value}')
                lines.extend((f'{RPC_NAME}_bucket{{{labels},le="+Inf"}} {count}',
                              f'{RPC_NAME}_sum{{{labels}}} {total}',
                              f'{RPC_NAME}_count{{{labels}}} {count}'))
            lines.extend((f"# HELP {PHASE_NAME} Throughput diagnostics; IPC roundtrip includes all phases.",
                          f"# TYPE {PHASE_NAME} histogram"))
            for phase, (buckets, total, count) in sorted(self._phases.items()):
                labels = f'phase="{phase}"'
                for bound, value in zip(BUCKETS, buckets):
                    lines.append(f'{PHASE_NAME}_bucket{{{labels},le="{bound:g}"}} {value}')
                lines.extend((f'{PHASE_NAME}_bucket{{{labels},le="+Inf"}} {count}',
                              f'{PHASE_NAME}_sum{{{labels}}} {total}',
                              f'{PHASE_NAME}_count{{{labels}}} {count}'))
            for name, label, counts in ((RECONNECT_NAME, "reason", self._reconnects),
                                        (ERROR_NAME, "kind", self._errors)):
                lines.extend((f"# HELP {name} Desktop client events.", f"# TYPE {name} counter"))
                lines.extend(f'{name}{{{label}="{value}"}} {count}' for value, count in sorted(counts.items()))
        return "\n".join(lines) + "\n"


RUM_METRICS = RumMetrics()
