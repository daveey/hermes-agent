"""Bounded full-check schedule and unchanged-snapshot structural verdicts.

An unchanged main/WAL/journal stat generation reuses a scanned snapshot. A
changed generation runs quick_check, or the full integrity_check when due.
These same-user markers are performance hints, not a security trust root;
repair/quarantine still require an independent-process confirmation.
"""
import json
import os
from pathlib import Path
import stat
import sqlite3
import tempfile
import time

FULL_CHECK_INTERVAL = 600.0


def _marker(path):
    return path.with_name(path.name + '.integrity-v1.json')


def snapshot(path):
    """No file opens/closes: never cancel SQLite's POSIX locks.

    ctime detects same-inode writes even if mtime is restored. WAL and rollback
    journals participate, including absence/replacement. Atime is irrelevant.
    """
    if os.name != 'posix':
        return None
    stamps = []
    for suffix in ('', '-wal', '-journal'):
        try:
            st = Path(str(path) + suffix).stat()
        except FileNotFoundError:
            if not suffix:
                return None
            stamps.append(None)
            continue
        except OSError:
            return None
        if (not stat.S_ISREG(st.st_mode) or not isinstance(st.st_ctime_ns, int)
                or st.st_ctime_ns <= 0):
            return None
        stamps.append([st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns])
    return stamps


def load(path, identity):
    if os.name != 'posix':
        return None
    fd = None
    try:
        fd = os.open(_marker(path), os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0) | os.O_NONBLOCK)
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_uid != getattr(os, 'getuid', lambda: -1)() or st.st_mode & 0o022:
            return None
        with os.fdopen(fd, 'rb') as stream:
            fd = None
            data = json.loads(stream.read(4097))
        if (data['version'] == 1 and data['identity'] == list(identity)
                and 0 <= time.time() - data['started_at'] < FULL_CHECK_INTERVAL):
            return data
    except (OSError, ValueError, TypeError, KeyError):
        pass
    finally:
        if fd is not None:
            os.close(fd)
    return None


def recent(path, identity):
    return load(path, identity) is not None


def remember(path, identity, started_at, *, checked_snapshot=None):
    """Atomic, best-effort publication; quick checks never renew the full clock."""
    temp = None
    try:
        fd, temp = tempfile.mkstemp(prefix='.integrity-', dir=path.parent)
        with os.fdopen(fd, 'w', encoding='utf-8') as stream:
            json.dump({'version': 1, 'identity': list(identity), 'started_at': started_at,
                       'snapshot': checked_snapshot}, stream)
        os.replace(temp, _marker(path))
    except OSError:
        pass
    finally:
        if temp is not None:
            try:
                Path(temp).unlink(missing_ok=True)
            except OSError:
                pass


def healthy_preprobe_identity(path):
    """Scan outside the schema turn; suspicion returns to its original guard."""
    from hermes_cli import kanban_db_connect as db

    identity = db._db_file_identity(path)
    if identity is None:
        return None
    resolved = path.resolve()
    if db._stranded_sidecars(resolved):
        return None
    started = time.time()
    before = snapshot(resolved)
    previous = load(resolved, identity)
    if previous is not None:
        if before is not None and before == previous.get('snapshot'):
            return identity
        for attempt in range(db._PROBE_TRANSIENT_RETRIES):
            probe = None
            try:
                probe = db._sqlite_connect(path)
                messages = [str(row[0]) for row in probe.execute('PRAGMA quick_check(1)').fetchall()]
                break
            except sqlite3.Error as exc:
                if not db._is_transient_sqlite_error(exc):
                    return None
                if attempt == db._PROBE_TRANSIENT_RETRIES - 1:
                    raise
                time.sleep(db._PROBE_TRANSIENT_BACKOFF_SECONDS[
                    min(attempt, len(db._PROBE_TRANSIENT_BACKOFF_SECONDS) - 1)])
            finally:
                if probe is not None:
                    probe.close()
        if not db._integrity_messages_ok(messages) or db._db_file_identity(path) != identity:
            return None
        full_started = previous['started_at']
    else:
        _messages, reason = db._probe_for_corruption(resolved)
        if reason is not None or db._db_file_identity(path) != identity:
            return None
        full_started = started
    # Publish an unchanged-snapshot verdict only when no main/WAL/journal write
    # raced the SQLite snapshot scan. Otherwise share only its full-check clock.
    stable = before if before is not None and before == snapshot(resolved) else None
    remember(resolved, identity, full_started, checked_snapshot=stable)
    return identity
