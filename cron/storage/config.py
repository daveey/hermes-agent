"""Profile-bound primary selection for cron's three live store paths."""
from __future__ import annotations

import hashlib
import json
import os
import socket
import sqlite3
from dataclasses import dataclass
from pathlib import Path

from dotenv import dotenv_values


@dataclass(frozen=True)
class PrimaryConfig:
    url: str
    token: str
    scope: str


def _read_env(path: Path) -> dict[str, str]:
    return {key: value for key, value in dotenv_values(path, encoding="utf-8-sig").items()
            if value is not None}


def primary_config(home: Path) -> PrimaryConfig | None:
    """Process > home .env > home CP file > default-root CP file for named profiles.

    PRIMARY=0 disables selection at any higher-precedence source.

    The scope hashes hostname + canonical home path, not the launch profile or PID. Moving a home
    or renaming a host requires an explicit data migration; restarts and profile multiplexing do not.
    """
    home = home.expanduser().resolve()
    from hermes_constants import get_default_hermes_root

    root = get_default_hermes_root().expanduser().resolve()
    # Only direct named profiles inherit CP credentials, never arbitrary descendant homes.
    root_file = _read_env(root / "aurora-cp.env") if home.parent == root / "profiles" else {}
    aurora_file = _read_env(home / "aurora-cp.env")
    home_file = _read_env(home / ".env")
    values = root_file | aurora_file | home_file | dict(os.environ)
    if values.get("HERMES_AURORA_PRIMARY", "").strip().lower() not in {"1", "true", "yes", "on"}:
        return None
    token_keys = ("HERMES_AURORA_CP_TOKEN", "HERMES_CP_API_TOKEN", "HERMES_CONTROL_PLANE_TOKEN")
    # Resolve aliases within each source before considering a lower-precedence source.
    token = next((source[k].strip() for source in (os.environ, home_file, aurora_file, root_file)
                  for k in token_keys if source.get(k, "").strip()), "")
    identity = socket.gethostname() + "\0" + str(home)
    scope = "home-" + hashlib.sha256(identity.encode()).hexdigest()
    url = values.get("HERMES_AURORA_CP_URL", "").strip() or "http://127.0.0.1:8780"
    return PrimaryConfig(url.rstrip("/"), token, scope)


def live_primary_config(home: Path) -> PrimaryConfig | None:
    """Gate live selection on this home's verified-import receipt, not inherited PRIMARY.

    primary_config remains available for the offline/quiesced importer before activation.
    Receipt publication is an operator handoff AFTER committed full-value parity, never a
    side effect of opening a store. A resolvable primary without a receipt refuses storage
    rather than silently creating or writing a local SQLite database.
    """
    home = home.expanduser().resolve()
    config = primary_config(home)
    if config is None:
        return None
    try:
        receipt = json.loads((home / "cron-aurora-primary.json").read_text(encoding="utf-8-sig"))
    except FileNotFoundError:
        raise sqlite3.OperationalError("missing cron activation receipt for configured primary") from None
    except (OSError, ValueError):
        raise sqlite3.OperationalError("cannot read cron activation receipt") from None
    if (not isinstance(receipt, dict) or type(receipt.get("version")) is not int
            or receipt.get("version") != 1 or receipt.get("scope") != config.scope):
        raise sqlite3.OperationalError("invalid cron activation receipt for this home")
    return config
