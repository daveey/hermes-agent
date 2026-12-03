"""Profile-bound primary selection for cron's three live store paths."""
from __future__ import annotations

import hashlib
import os
import socket
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class PrimaryConfig:
    url: str
    token: str
    scope: str


def _read_env(path: Path) -> dict[str, str]:
    try:
        lines = path.read_text(encoding="utf-8-sig").splitlines()
    except FileNotFoundError:
        return {}
    values = {}
    for raw in lines:
        key, sep, value = raw.strip().partition("=")
        if sep and key and not key.startswith("#"):
            values[key.strip()] = value.strip().strip("\"'")
    return values


def primary_config(home: Path) -> PrimaryConfig | None:
    """Explicit process values override this home's .env and aurora-cp.env, including PRIMARY=0.

    The scope hashes hostname + canonical home path, not the launch profile or PID. Moving a home
    or renaming a host requires an explicit data migration; restarts and profile multiplexing do not.
    """
    home = home.expanduser().resolve()
    files = _read_env(home / "aurora-cp.env") | _read_env(home / ".env")
    values = files | dict(os.environ)
    if values.get("HERMES_AURORA_PRIMARY", "").strip().lower() not in {"1", "true", "yes", "on"}:
        return None
    token_keys = ("HERMES_AURORA_CP_TOKEN", "HERMES_CP_API_TOKEN", "HERMES_CONTROL_PLANE_TOKEN")
    token = next((source[k].strip() for source in (os.environ, files)
                  for k in token_keys if source.get(k, "").strip()), "")
    identity = socket.gethostname() + "\0" + str(home)
    scope = "home-" + hashlib.sha256(identity.encode()).hexdigest()
    url = values.get("HERMES_AURORA_CP_URL", "").strip() or "http://127.0.0.1:8780"
    return PrimaryConfig(url.rstrip("/"), token, scope)
