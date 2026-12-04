"""Profile-bound primary selection for cron's three live store paths."""
from __future__ import annotations

import hashlib
import json
import os
import socket
import sqlite3
from dataclasses import dataclass
from pathlib import Path

from hermes_cli import aurora_env


@dataclass(frozen=True)
class PrimaryConfig:
    url: str
    token: str
    scope: str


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
    root_file = (aurora_env.read_dotenv_file(root / "aurora-cp.env", allow_empty=True)
                 if home.is_dir() and home.parent == root / "profiles" else {})
    aurora_file = aurora_env.read_dotenv_file(home / "aurora-cp.env", allow_empty=True)
    home_file = aurora_env.read_dotenv_file(home / ".env", allow_empty=True)
    values = root_file | aurora_file | home_file | dict(os.environ)
    selected = values.get("HERMES_AURORA_PRIMARY", "").strip().lower() in aurora_env.TRUTHY
    if "HERMES_AURORA_CRON" in values:
        declaration = values["HERMES_AURORA_CRON"].strip().lower()
        if declaration not in aurora_env.TRUTHY | {"0", "false", "no", "off"}:
            raise sqlite3.OperationalError("invalid HERMES_AURORA_CRON declaration")
        selected = declaration in aurora_env.TRUTHY
    if not selected:
        return None
    # Resolve aliases within each source before considering a lower-precedence source.
    sources = (os.environ, home_file, aurora_file, root_file)
    token = aurora_env.resolve_cp_token(sources=sources, keys=aurora_env.PRIMARY_TOKEN_ENV_KEYS) or ""
    identity = socket.gethostname() + "\0" + str(home)
    scope = "home-" + hashlib.sha256(identity.encode()).hexdigest()
    url = values.get("HERMES_AURORA_CP_URL", "").strip() or aurora_env.DEFAULT_CP_URL
    return PrimaryConfig(url.rstrip("/"), token, scope)


def _receipt_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("conflicting duplicate cron receipt key")
        result[key] = value
    return result


def live_primary_config(home: Path, *, importing: bool = False) -> PrimaryConfig | None:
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
        receipt = json.loads((home / "cron-aurora-primary.json").read_text(encoding="utf-8-sig"),
                             object_pairs_hook=_receipt_object)
    except FileNotFoundError:
        raise sqlite3.OperationalError("missing cron activation receipt for configured primary") from None
    except (OSError, ValueError):
        raise sqlite3.OperationalError("cannot read cron activation receipt") from None
    if (not isinstance(receipt, dict) or type(receipt.get("version")) is not int
            or receipt.get("version") != 1 or receipt.get("scope") != config.scope):
        raise sqlite3.OperationalError("invalid cron activation receipt for this home")
    phase = receipt.get("phase", "ready")  # B1/B9 version-1 receipts remain valid.
    if not isinstance(phase, str) or phase not in {"ready", "catching-up"} or (phase == "catching-up" and not importing):
        raise sqlite3.OperationalError("cron activation requires mandatory catch-up completion")
    return config
