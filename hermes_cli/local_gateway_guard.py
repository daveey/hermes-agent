"""Warn when creating a local CLI session while Desktop's active gateway is remote. [daveey]"""
from __future__ import annotations

import os
import socket
import sys
from typing import Optional

_HUMAN_SOURCES = frozenset({"", "cli", "tui"})
_SILENCE_ENV = "HERMES_ALLOW_LOCAL_GATEWAY"


def _endpoint_label(entry: dict) -> str:
    host = str(entry.get("host") or "").strip()
    if host:
        user = str(entry.get("user") or "").strip()
        return f"{user}@{host}" if user else host
    raw_url = entry.get("url")
    if raw_url:
        from hermes_cli.gateway_connections_normalize import host_label_from_base_url
        return host_label_from_base_url(raw_url) or ""
    return ""


def remote_gateway_warning(*, source: Optional[str] = None) -> Optional[str]:
    """Return a warning if Desktop's saved registry points to a non-local gateway, else None."""
    from utils import is_truthy_value

    if is_truthy_value(os.environ.get(_SILENCE_ENV)):
        return None
    if os.environ.get("HERMES_TUI_GATEWAY_URL", "").strip():
        return None
    normalized_source = str(source or "").strip().lower()
    if normalized_source not in _HUMAN_SOURCES:
        return None
    env_source = str(os.environ.get("HERMES_SESSION_SOURCE", "") or "").strip().lower()
    if env_source and env_source not in _HUMAN_SOURCES:
        return None

    try:
        from hermes_cli.gateway_connections import read_registry
        registry = read_registry()
    except Exception:  # health: allow BLE001 -- advisory warning must never block session creation
        return None

    if not isinstance(registry, dict):
        return None
    launch_mode = registry.get("launchMode") or "primary"
    target_id = registry.get("lastUsed") if launch_mode == "last-used" else registry.get("primary")
    if not isinstance(target_id, str) or not target_id or target_id == "local":
        return None

    connections = registry.get("connections")
    if not isinstance(connections, list):
        return None
    entry = next(
        (c for c in connections if isinstance(c, dict) and c.get("id") == target_id),
        None,
    )
    if not entry or entry.get("kind") == "local":
        return None

    label = str(entry.get("label") or target_id).strip()
    endpoint = _endpoint_label(entry)
    try:
        local_host = socket.gethostname()
    except OSError:
        local_host = "localhost"
    where = f" ({endpoint})" if endpoint else ""
    return (
        f"Warning: creating session on local gateway ({local_host}), but Hermes Desktop's "
        f"active gateway is '{label}'{where}. Run on that host to attach there, or set "
        f"{_SILENCE_ENV}=1 to silence."
    )


def warn_if_remote_gateway_primary(*, source: Optional[str] = None, stream=None) -> Optional[str]:
    """Emit :func:`remote_gateway_warning` to *stream* (default stderr) when applicable."""
    warning = remote_gateway_warning(source=source)
    if warning:
        print(warning, file=stream or sys.stderr)
    return warning
