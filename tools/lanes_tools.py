"""Service-gated lane policy tools. All semantics and authority belong to CP."""
from __future__ import annotations

import json

from hermes_cli.control_plane import ControlPlaneError
from hermes_cli.lanes import policy
from tools.registry import registry

_HANDLERS = {
    "lanes_describe": policy.describe,
    "lanes_view": policy.view,
    "lanes_set": policy.set_policy,
    "lanes_trigger_role": policy.trigger,
    "lanes_history": policy.history,
}


def dispatch(name: str, args: dict, **kwargs) -> str:
    try:
        params = dict(args)
        if name in {"lanes_set", "lanes_trigger_role"}:
            params["session_id"] = kwargs.get("session_id") or ""
            if not params["session_id"]:
                raise ValueError("A caller session_id is required for agent attribution")
        if name == "lanes_set":
            for field in ("expected_revision", "dry_run"):
                if field not in params:
                    raise ValueError(f"{field} is required")
        result = _HANDLERS[name](policy.client(), **params)
    except ControlPlaneError as exc:
        # The transport's message is truncated; detail is the complete CP body.
        result = {"error": str(exc), "status": exc.status, "detail": exc.detail}
    except (ValueError, OSError) as exc:
        result = {"error": str(exc)}
    return json.dumps(result, ensure_ascii=False)


_LANE = {"type": "string", "description": "Lane name."}
_SCHEMAS = {
    "lanes_describe": (
        "Discover the current CP lane-policy schema and switch documentation. Lanes are uncapped; do not set numeric concurrency caps.",
        {}, [],
    ),
    "lanes_view": (
        "Read one lane's policy, or all lanes. Includes revision, effective values, overridden_by and manager cadence; preserve null concurrency values.",
        {"lane": _LANE}, [],
    ),
    "lanes_set": (
        "Patch lane policy with an attributed reason. Discover switch values from CP; lanes are uncapped (preserve null). Both dry_run and expected_revision are required: preview first, then explicitly apply against the read revision. CP 403/409/422 bodies are returned intact.",
        {"lane": _LANE,
         "changes": {"type": "object", "description": "Switch key to value; null clears a switch to default. No numeric concurrency caps.", "additionalProperties": True},
         "reason": {"type": "string", "description": "Required explanation for this change."},
         "ttl_seconds": {"type": "integer", "description": "Optional duration, validated by CP."},
         "dry_run": {"type": "boolean"},
         "expected_revision": {"type": "integer"}},
        ["lane", "changes", "reason", "expected_revision", "dry_run"],
    ),
    "lanes_trigger_role": (
        "Trigger a lane role through CP. Discover roles from the policy schema. Supply an idempotency_key for bounded one-shot roles; CP validates and deduplicates.",
        {"lane": _LANE, "role": {"type": "string"}, "idempotency_key": {"type": "string"}},
        ["lane", "role"],
    ),
    "lanes_history": (
        "Read lane policy change history, including actor, reason and diff.",
        {"lane": _LANE, "limit": {"type": "integer", "default": 50}}, ["lane"],
    ),
}


def _handler(name):
    return lambda args, **kwargs: dispatch(name, args, **kwargs)


for _name, (_description, _properties, _required) in _SCHEMAS.items():
    registry.register(
        name=_name, toolset="lanes",
        schema={"name": _name, "description": _description,
                "parameters": {"type": "object", "properties": _properties, "required": _required}},
        handler=_handler(_name), check_fn=policy.configured,
    )
