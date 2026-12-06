"""Read-only Aurora state cursor for gateway ``sessions.changed`` broadcasts."""
from __future__ import annotations

import hashlib
import os
from pathlib import Path

from hermes_cli import aurora_env
from hermes_cli.control_plane import ControlPlaneClient


def aurora_cp_target(home: Path) -> tuple[str, str]:
    """Resolve ``(url, token)`` for an Aurora-primary home without opening SessionDB."""
    home = home.expanduser()
    root = home.parent.parent if home.parent.name == "profiles" else home
    sources = [
        aurora_env.read_dotenv_file(base / filename, allow_empty=True)
        for base in dict.fromkeys((root, home))
        for filename in (".env", "aurora-cp.env")
    ]
    sources.append(dict(os.environ))
    sources.reverse()
    url = aurora_env.resolve_cp_url(
        sources=sources, keys=aurora_env.AURORA_URL_ENV_KEYS, default=aurora_env.DEFAULT_CP_URL
    ).rstrip("/")
    token = aurora_env.resolve_cp_token(sources=sources, keys=aurora_env.PRIMARY_TOKEN_ENV_KEYS) or ""
    if not token:
        raise RuntimeError("Aurora sessions cursor requires a control-plane token")
    return url, token


def aurora_state_cursor(url: str, token: str) -> tuple[str, str, str, int]:
    """Read the O(1) ``state_events`` cursor from Aurora CP.

    Failures propagate so the watcher retains its last successful baseline.
    """
    client = ControlPlaneClient(url, token=token, timeout=0.5)
    result = client.request("GET", "/v1/state/cursor")
    cursor = result.get("cursor") if isinstance(result, dict) else None
    if type(cursor) is not int or cursor < 0:
        raise ValueError("Invalid Aurora state cursor")
    token_fp = hashlib.sha256(token.encode("utf-8")).hexdigest()[:12]
    return ("aurora", url, token_fp, cursor)
