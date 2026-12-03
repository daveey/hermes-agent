"""Cron storage selection; config and connection implement the live Aurora adapter."""
from __future__ import annotations

from pathlib import Path

from cron.storage.config import live_primary_config
from cron.storage.connection import Connection
from hermes_constants import get_hermes_home


def connect_primary(path: Path, *, home: Path | None = None) -> Connection | None:
    """Only exact owning-home store paths are eligible; explicit fixture paths remain SQLite."""
    home = (home if home is not None else get_hermes_home()).resolve()
    if path.resolve() not in {(home / "cron" / name).resolve() for name in (
        "executions.db", "notepad.db", "deliveries.db"
    )}:
        return None
    config = live_primary_config(home)
    return Connection(config) if config is not None else None


def is_primary_path(path: Path) -> bool:
    """Existence checks must not skip Aurora rows after the SQLite file is quarantined."""
    return connect_primary(path) is not None
