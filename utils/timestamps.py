"""ISO-8601 timestamp parsing helpers."""

from __future__ import annotations

from datetime import datetime, tzinfo
from typing import Any, Optional


def parse_iso_datetime(
    value: Any,
    *,
    default_tz: Optional[tzinfo] = None,
) -> Optional[datetime]:
    """Parse an ISO-8601 string into a ``datetime``, or ``None`` when empty/malformed.

    Accepts ``Z`` suffixes and ``+HHMM``/``+HH:MM`` offsets. When *default_tz* is given,
    naive timestamps receive ``tzinfo=default_tz``.
    """
    if not isinstance(value, str):
        return None
    text = value.strip()
    if not text:
        return None
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if default_tz is not None and parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=default_tz)
    return parsed


def parse_iso_epoch(
    value: Any,
    *,
    default_tz: Optional[tzinfo] = None,
) -> Optional[float]:
    """Parse an ISO-8601 string into Unix epoch seconds, or ``None`` when invalid."""
    parsed = parse_iso_datetime(value, default_tz=default_tz)
    if parsed is None:
        return None
    try:
        return parsed.timestamp()
    except (OverflowError, OSError, ValueError):
        return None
