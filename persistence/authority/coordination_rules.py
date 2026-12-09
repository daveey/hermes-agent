"""Delegation replay age and stored JSON object normalization."""

from __future__ import annotations

import json
from persistence.authority.coordination import DELEGATION_REPLAY_MAX_AGE_SECONDS
from typing import Any, Optional


def _past_replay_age(now: float, completed_at: Optional[float], dispatched_at: Optional[float]) -> bool:
    age_basis = completed_at or dispatched_at
    return bool(age_basis) and (now - age_basis) > DELEGATION_REPLAY_MAX_AGE_SECONDS


def _json_object(raw: Optional[str]) -> dict[str, Any]:
    try:
        value = json.loads(raw) if raw else {}
    except ValueError:
        return {}
    return value if isinstance(value, dict) else {}
