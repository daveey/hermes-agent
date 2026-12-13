"""Thin, attributed Aurora lane-policy client shared by tools and CLI.

CP owns switch values, validation and authority. No local lane-policy fallback.
"""
from __future__ import annotations

import copy
from collections import OrderedDict
from threading import Lock
from urllib.parse import quote

from hermes_constants import get_hermes_home, profile_name_for_home
from hermes_cli import control_plane
from hermes_cli.aurora_kanban import AuroraKanbanClient, control_plane_token

_SCHEMA_CACHE: OrderedDict[tuple[str, str, object], dict] = OrderedDict()
_SCHEMA_LOCK = Lock()


def configured() -> bool:
    return bool(control_plane.configured_url(read_file=True))


def client() -> AuroraKanbanClient:
    url = control_plane.configured_url(read_file=True)
    if not url:
        raise ValueError("Aurora control plane is not configured")
    return AuroraKanbanClient(
        base_url=url,
        api_token=control_plane.configured_token(read_file=True) or control_plane_token(),
    )


def actor(session_id: str) -> str:
    profile = profile_name_for_home(get_hermes_home()) or "default"
    return f"agent:{profile}:{session_id or 'cli'}"


def _path(lane: str) -> str:
    if not lane or not lane.strip():
        raise ValueError("lane is required")
    return f"/v1/lanes/{quote(lane, safe='')}"


def describe(cp: AuroraKanbanClient) -> dict:
    # Revalidate the version on discovery: a deploy must not leave a long-lived
    # gateway using obsolete switch definitions. Scope reuse to endpoint + auth.
    schema = cp.request("GET", "/v1/lanes/policy/schema")
    key = (cp.base_url, cp.api_token or "", schema.get("schema_version"))
    with _SCHEMA_LOCK:
        if key not in _SCHEMA_CACHE:
            _SCHEMA_CACHE[key] = copy.deepcopy(schema)
        _SCHEMA_CACHE.move_to_end(key)
        while len(_SCHEMA_CACHE) > 16:
            _SCHEMA_CACHE.popitem(last=False)
        return copy.deepcopy(_SCHEMA_CACHE[key])


def view(cp: AuroraKanbanClient, lane: str | None = None) -> dict:
    if lane:
        return cp.request("GET", _path(lane) + "/policy")
    inventory = cp.request("GET", "/v1/lanes")
    return {"lanes": [view(cp, row["name"]) for row in inventory["lanes"]]}


def set_policy(cp: AuroraKanbanClient, *, lane: str, changes: dict, reason: str,
               session_id: str = "", ttl_seconds: int | None = None,
               dry_run: bool | None = None, expected_revision: int | None = None) -> dict:
    if type(expected_revision) is not int:
        raise ValueError("expected_revision must be an explicit integer")
    if type(dry_run) is not bool:
        raise ValueError("dry_run must be an explicit boolean")
    if not isinstance(changes, dict) or not changes:
        raise ValueError("changes must be a nonempty object")
    if not reason or not reason.strip():
        raise ValueError("reason is required")
    # Lanes are uncapped. Null remains a valid clearing operation; never
    # translate it to zero, omit it, or advertise numeric concurrency controls.
    for key, value in changes.items():
        if (key in {"max_concurrent_runs", "throttle.cap"} or key.startswith("automation.") and key.endswith("_cap")) and value is not None:
            raise ValueError("Lanes are uncapped; numeric concurrency caps are not supported")
    body = {"actor": actor(session_id), "changes": changes, "reason": reason, "dry_run": dry_run}
    if ttl_seconds is not None:
        body["ttl_seconds"] = ttl_seconds
    body["expected_revision"] = expected_revision
    return cp.request("PATCH", _path(lane) + "/policy", body=body)


def trigger(cp: AuroraKanbanClient, *, lane: str, role: str, session_id: str = "",
            idempotency_key: str | None = None) -> dict:
    body = {"actor": actor(session_id)}
    if idempotency_key is not None:
        body["idempotency_key"] = idempotency_key
    return cp.request("POST", _path(lane) + f"/roles/{quote(role, safe='')}/trigger", body=body)


def history(cp: AuroraKanbanClient, *, lane: str, limit: int = 50) -> dict:
    return cp.request("GET", _path(lane) + "/policy/history", query={"limit": limit})
