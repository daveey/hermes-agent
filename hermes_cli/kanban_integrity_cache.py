"""Bounded full-check scheduling hint; never a replacement for quick_check.

SQLite's quick_check scans b-trees but omits index/table correspondence. A
healthy full check is shared for at most ten minutes on one file generation;
every cold connection still performs quick_check. Thus structural damage is
checked now, index-only damage within the full-check interval. Repair and
quarantine always go through the independent-process confirmation guard.
"""
import json
import os
from pathlib import Path
import stat
import tempfile
import time

FULL_CHECK_INTERVAL = 600.0


def _marker(path):
    return path.with_name(path.name + '.integrity-v1.json')


def recent(path, identity):
    if os.name != 'posix':
        return False
    fd = None
    try:
        fd = os.open(_marker(path), os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0) | os.O_NONBLOCK)
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_uid != getattr(os, 'getuid', lambda: -1)() or st.st_mode & 0o022:
            return False
        with os.fdopen(fd, 'rb') as stream:
            fd = None
            data = json.loads(stream.read(4097))
        return (data['version'] == 1 and data['identity'] == list(identity)
                and 0 <= time.time() - data['started_at'] < FULL_CHECK_INTERVAL)
    except (OSError, ValueError, TypeError, KeyError):
        return False
    finally:
        if fd is not None:
            os.close(fd)


def remember(path, identity, started_at):
    """Atomic, best-effort publication; never extend freshness to completion time."""
    temp = None
    try:
        fd, temp = tempfile.mkstemp(prefix='.integrity-', dir=path.parent)
        with os.fdopen(fd, 'w', encoding='utf-8') as stream:
            json.dump({'version': 1, 'identity': list(identity), 'started_at': started_at}, stream)
        os.replace(temp, _marker(path))
    except OSError:
        pass
    finally:
        if temp is not None:
            try:
                Path(temp).unlink(missing_ok=True)
            except OSError:
                pass
