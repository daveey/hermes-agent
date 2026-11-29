"""Is a SQLite WAL commit still unpublished? Read from the kernel's lock table. [daveey]

A WAL writer appends and syncs its frames while it holds the write lock (byte 120
of ``-shm``), publishes them in the memory-mapped index, then releases the lock.
The append is the last file event and the last stat change of a commit, so a
reader woken by it can run before the commit is visible. Whether that writer is
still inside its commit is exact in ``/proc/locks``, for locks of this process
too.

The lock file is never opened here: closing any descriptor of a file drops every
POSIX lock this process holds on it, including SQLite's own.
"""
from __future__ import annotations

import os

_LOCKS = '/proc/locks'
_WAL_WRITE_BYTE = 120


def available() -> bool:
    """False where the lock table cannot be read; such a host keeps a polled exact key."""
    try:
        with open(_LOCKS, 'rb') as handle:
            handle.read(1)
        return True
    except OSError:
        return False


def _write_locked_inodes() -> set[int]:
    held = set()
    with open(_LOCKS, 'rb') as handle:
        for line in handle.read().split(b'\n'):
            # "12: POSIX  ADVISORY  WRITE 4242 fd:01:5767 120 120"; a blocked waiter adds "->".
            fields = line.split()
            if len(fields) < 7 or fields[-5] != b'WRITE' or fields[-7] not in (b'POSIX', b'OFDLCK'):
                continue
            end = fields[-1]
            if int(fields[-2]) <= _WAL_WRITE_BYTE and (end == b'EOF' or int(end) >= _WAL_WRITE_BYTE):
                held.add(int(fields[-3].rsplit(b':', 1)[1]))
    return held


def commit_in_flight(path) -> bool:
    """True while any process holds the WAL write lock of the database at ``path``.

    Matched by inode alone (the table prints the superblock device, which is not
    ``st_dev`` on every filesystem). A same-numbered inode elsewhere can only add
    a recheck. Raises OSError when the lock table is unreadable.
    """
    try:
        inode = os.stat(str(path) + '-shm').st_ino
    except FileNotFoundError:
        return False  # no connection is open in WAL mode
    return inode in _write_locked_inodes()
