"""Profile-bound Aurora cron storage; runtime construction never opens local databases."""
from __future__ import annotations

from contextlib import contextmanager
from pathlib import Path

from cron.storage.config import live_primary_config
from cron.storage.connection import Connection
from hermes_constants import get_hermes_home
from persistence.core.errors import StoreUnavailable


def connect_primary(path: Path, *, home: Path | None = None) -> Connection:
    """Open only an activated Aurora scope for the exact owning-home store path."""
    home = (home if home is not None else get_hermes_home()).resolve()
    if path.resolve() not in {(home / "cron" / name).resolve() for name in (
        "executions.db", "notepad.db", "deliveries.db"
    )}:
        raise StoreUnavailable("cron store path does not belong to the active home")
    config = live_primary_config(home)
    if config is None:
        raise StoreUnavailable("cron requires scoped Aurora activation; local storage is retired")
    return Connection(config)


def is_primary_path(path: Path) -> bool:
    """Existence checks must not skip Aurora rows after source-file quarantine."""
    connect_primary(path).close()
    return True


@contextmanager
def transaction(conn: Connection):
    """Commit on success, roll back on failure, and always release the remote handle."""
    try:
        with conn:
            yield conn
    finally:
        conn.close()


def run_batch(conn: Connection, statements, *, read_only: bool = False):
    """Execute statements atomically in one Aurora POST /exec."""
    return conn.exec_batch(statements, read_only=read_only)


def run_one(conn: Connection, sql: str, parameters=(), *, read_only: bool = False):
    """Execute one statement via Aurora POST /exec."""
    return run_batch(conn, [(sql, parameters)], read_only=read_only)[0]
