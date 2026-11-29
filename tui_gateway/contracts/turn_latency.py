"""Shared optional turn-observation wire identity."""
from .base import Params


class TurnLatencyTrace(Params):
    """Opaque observation IDs, never routing or authorization."""

    trace_id: str
    root_span_id: str
