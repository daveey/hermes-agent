"""Connection admission and activation share a per-home, cross-process fence."""
from __future__ import annotations

from persistence.core.errors import StoreUnavailable, PersistenceError

import os
from contextlib import contextmanager
from pathlib import Path

from pm.filesystem import lock_path


@contextmanager
def admission(home: Path):
    # Keep the inode permanently: removing a lock file can split waiting owners.
    fd = lock_path(home / "shared-metrics-handoff.lock", timeout=30)
    if fd is None:
        raise StoreUnavailable("shared metrics handoff admission timed out")
    try:
        yield
    finally:
        os.close(fd)