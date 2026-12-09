"""Explicit historical oracles for retired external SQLite conveniences.

These functions are not imported by packaged runtime. Unit files opt into the
old snapshot/extraction contract; production refusal is tested separately.
"""
import contextlib
import logging
import os
from pathlib import Path
import shutil
import sqlite3
import time

import pytest

from browser.real_profile_logins import _login_data_paths
from browser.session_real_profile import _CHROME_EPOCH_OFFSET_S
from tools.read_extract import (ExtractionError, _SQLITE_MAGIC, _SQLITE_PREVIEW_ROWS,
                               _SQLITE_MAX_TABLES, _sqlite_cell)

logger = logging.getLogger(__name__)

def _copy_auth_file(src_file: str, dst_file: str, *, deadline_s: float | None = None) -> str | None:
    """Copy auth state; returns None on success, else WHY the file could not be snapshotted.
    A DB that cannot be backed up consistently within the deadline is refused, never raw-copied."""
    from hermes_cli.browser_connect import _SQLITE_AUTH_DBS, _AUTH_BACKUP_DEADLINE_S, _AUTH_DB_LOCKED
    os.makedirs(os.path.dirname(dst_file), exist_ok=True)
    try:
        if os.path.basename(src_file) in _SQLITE_AUTH_DBS:
            deadline = time.monotonic() + (_AUTH_BACKUP_DEADLINE_S if deadline_s is None else deadline_s)
            last_remaining: list[int | None] = [None]

            def check_deadline(_status: int, remaining: int, total: int) -> None:
                # A held write lock makes every step fail with ``remaining`` unchanged; a
                # large DB on a slow disk keeps shrinking it. Only the former is "locked" —
                # the all-locked message tells the user to quit the browser.
                before = total if last_remaining[0] is None else last_remaining[0]
                last_remaining[0] = remaining
                if _status != sqlite3.SQLITE_DONE and time.monotonic() >= deadline:
                    if remaining < before:
                        raise TimeoutError(f"SQLite backup exceeded {_AUTH_BACKUP_DEADLINE_S:g}s "
                                           "while still making progress")
                    raise TimeoutError(_AUTH_DB_LOCKED)

            # SQLite must coordinate both ends: immutable ignores committed source WAL,
            # while replacing only the destination file can replay its abandoned WAL.
            # Connection busy timeouts do not bound backup's retry loop; its callback does.
            with contextlib.closing(sqlite3.connect(
                    Path(src_file).resolve().as_uri() + "?mode=ro", uri=True, timeout=0.0)) as source:
                with contextlib.closing(sqlite3.connect(dst_file, timeout=0.0)) as out:
                    source.backup(out, pages=256, progress=check_deadline, sleep=0.1)
        else:
            shutil.copy2(src_file, dst_file)
        return None
    except (OSError, sqlite3.Error) as e:
        # A raw DB copy can lose committed WAL or overwrite a locked destination.
        logger.debug("real-profile: could not copy %s: %s", src_file, e)
        return str(e) or type(e).__name__

def _snapshot_cookie_rows(copy_dir: str) -> int:
    """Unexpired persistent cookies in the snapshot the copy-browser will open (0 when none/unreadable).
    Session cookies (expiry 0) are left out: a fresh start does not load them, whatever the key."""
    default = Path(copy_dir) / "Default"
    db = next((p for p in (default / "Network" / "Cookies", default / "Cookies") if p.is_file()), None)
    if db is None:
        return 0
    now = int((time.time() + _CHROME_EPOCH_OFFSET_S) * 1_000_000)
    try:
        with contextlib.closing(sqlite3.connect(f"{db.absolute().as_uri()}?mode=ro", uri=True)) as con:
            return int(con.execute("SELECT count(*) FROM cookies WHERE expires_utc > ?", (now,)).fetchone()[0])
    except sqlite3.Error as exc:
        logger.debug("real-profile: could not count the snapshot's cookies in %s: %s", db, exc)
        return 0

def read_login_metadata(copy_dir: str) -> list[dict[str, str]]:
    """``[{origin_url, username}, …]`` for every non-blocklisted saved login, deduped on (origin_url,
    username). ``origin_url`` is the full saved sign-in URL (path preserved — a login saved at
    ``https://example.com/account/login`` resolves there, not at the bare root). Reads plaintext
    columns only; never the encrypted ``password_value``."""
    seen: set[tuple[str, str]] = set()
    out: list[dict[str, str]] = []
    for db in _login_data_paths(copy_dir):
        try:
            # mode=ro WITHOUT immutable=1: the real browser mutating its own store commits changes
            # into a WAL file first, and immutable=1 tells SQLite to ignore the WAL, so logins saved
            # or changed this session would read back stale/missing. Read-only still prevents writes.
            # Build the file: URI from the path with pathlib so a '#', '?' or space in any directory
            # component is percent-escaped — a bare f"file:{db}" truncates at the first '#' and the
            # query string, silently opening the wrong (or an empty) database.
            # ``as_uri()`` raises ValueError on a RELATIVE path, and ``HERMES_HOME=./root`` (a
            # supported setting) makes the copy dir relative — resolve to absolute first so the
            # picker still lists instead of the ValueError escaping the sqlite3.Error handler.
            con = sqlite3.connect(f"{db.absolute().as_uri()}?mode=ro", uri=True)
        except sqlite3.Error as exc:
            logger.debug("real-profile logins: cannot open %s: %s", db, exc)
            continue
        try:
            rows = con.execute(
                "SELECT origin_url, username_value FROM logins "
                "WHERE blacklisted_by_user = 0 AND origin_url <> ''"
            ).fetchall()
        except sqlite3.Error as exc:
            logger.debug("real-profile logins: cannot query %s: %s", db, exc)
            rows = []
        finally:
            con.close()
        for origin_url, username in rows:
            url, user = str(origin_url or ""), str(username or "")
            key = (url, user)
            if url and key not in seen:
                seen.add(key)
                out.append({"origin_url": url, "username": user})
    return out

def _extract_sqlite(path: str) -> str:
    """Render a SQLite file as a schema overview: per table the CREATE statement, row count and the
    first rows. A ``.db`` that is not SQLite raises ExtractionError so read_file reports the real type."""
    import sqlite3

    with open(path, "rb") as fh:
        if fh.read(len(_SQLITE_MAGIC)) != _SQLITE_MAGIC:
            raise ExtractionError("not a SQLite database (magic bytes do not match)")
    # Read-only URI: never create or mutate; immutable=1 also skips WAL/journal sidecars so a live
    # database that another process has open is still readable without taking locks.
    uri = Path(path).resolve().as_uri() + "?mode=ro&immutable=1"
    con = sqlite3.connect(uri, uri=True)
    try:
        objs = con.execute(
            "SELECT type, name, sql FROM sqlite_master WHERE sql IS NOT NULL ORDER BY type DESC, name"
        ).fetchall()
        out = ["# SQLite database", ""]
        tables = [o for o in objs if o[0] == "table"]
        others = [o for o in objs if o[0] != "table"]
        out.append(f"{len(tables)} table(s), {len(others)} index/view/trigger(s)")
        for _, name, sql in tables[:_SQLITE_MAX_TABLES]:
            quoted = '"' + name.replace('"', '""') + '"'
            count = con.execute(f"SELECT COUNT(*) FROM {quoted}").fetchone()[0]
            out += ["", f"## {name}  ({count:,} rows)", sql.strip()]
            cur = con.execute(f"SELECT * FROM {quoted} LIMIT {_SQLITE_PREVIEW_ROWS}")
            cols = [d[0] for d in cur.description]
            rows = cur.fetchall()
            if rows:
                out.append("| " + " | ".join(cols) + " |")
                out.append("|" + "---|" * len(cols))
                for row in rows:
                    cells = [_sqlite_cell(v) for v in row]
                    out.append("| " + " | ".join(cells) + " |")
        if len(tables) > _SQLITE_MAX_TABLES:
            out.append(f"\n... {len(tables) - _SQLITE_MAX_TABLES} more tables omitted")
        if others:
            out += ["", "## Indexes / views / triggers"] + [f"- {t} {n}" for t, n, _ in others]
        out += ["", "Query it with the terminal: sqlite3 <path> 'SELECT ...'  (or Python's sqlite3 module)."]
        return "\n".join(out)
    except sqlite3.DatabaseError as exc:
        raise ExtractionError(f"SQLite read failed: {exc}") from exc
    finally:
        con.close()

@pytest.fixture
def external_sqlite_oracles(monkeypatch):
    from browser import real_profile_logins, session_real_profile
    from hermes_cli import browser_connect
    from tools import read_extract
    monkeypatch.setattr(browser_connect, '_copy_auth_file', _copy_auth_file)
    monkeypatch.setattr(browser_connect, 'sqlite3', sqlite3, raising=False)
    monkeypatch.setattr(session_real_profile, '_snapshot_cookie_rows', _snapshot_cookie_rows)
    monkeypatch.setattr(real_profile_logins, 'read_login_metadata', read_login_metadata)
    for extension in ('.db', '.sqlite', '.sqlite3'):
        monkeypatch.setitem(read_extract._STDLIB_EXTRACTORS, extension, _extract_sqlite)
