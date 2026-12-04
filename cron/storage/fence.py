"""POSIX handoff leases: constructors and post-send bookkeeping outlive DB handles.

Shared leases cover local schema creation and the whole delivery settlement, not
just a no-FD observation. Prepare takes an exclusive, nonblocking lease. SQLite
triggers remain the durable fence for retained connections after leases finish.
"""
from __future__ import annotations

import os
from contextlib import contextmanager
from pathlib import Path


@contextmanager
def activity(home: Path, *, exclusive: bool = False):
    """Yield admission; exclusive preparation never waits for live work to finish."""
    if os.name == "nt":
        if exclusive:
            raise RuntimeError("online cron handoff requires POSIX file leases")
        yield True
        return
    import fcntl

    home = Path(home).resolve()
    home.mkdir(parents=True, exist_ok=True)
    with (home / ".cron-source-activity.lock").open("a") as lock:
        flags = fcntl.LOCK_EX | fcntl.LOCK_NB if exclusive else fcntl.LOCK_SH
        try:
            fcntl.flock(lock, flags)
        except BlockingIOError:
            yield False
            return
        try:
            yield True
        finally:
            fcntl.flock(lock, fcntl.LOCK_UN)


@contextmanager
def constructor(path: Path):
    """Fixture overrides stay local; real owning-home constructors lease creation."""
    from hermes_constants import get_hermes_home

    home = get_hermes_home().resolve()
    if path.resolve() not in {(home / "cron" / name).resolve() for name in (
        "executions.db", "notepad.db", "deliveries.db"
    )}:
        yield
        return
    with activity(home):
        yield
