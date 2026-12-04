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
    if config is None and (home / "cron-source-fenced.json").exists():
        import sqlite3
        raise sqlite3.OperationalError("cron source fenced; scoped Aurora activation required")
    return Connection(config) if config is not None else None


def is_primary_path(path: Path) -> bool:
    """Existence checks must not skip Aurora rows after the SQLite file is quarantined."""
    return connect_primary(path) is not None


def run_batch(conn, statements, *, read_only: bool = False):
    """Execute statements in one atomic POST /exec on Aurora, or locally on SQLite."""
    if isinstance(conn, Connection):
        return conn.exec_batch(statements, read_only=read_only)
    return [conn.execute(sql, params) for sql, params in statements]


def run_one(conn, sql: str, parameters=(), *, read_only: bool = False):
    """Execute a single statement via POST /exec on Aurora, or locally on SQLite."""
    return run_batch(conn, [(sql, parameters)], read_only=read_only)[0]
