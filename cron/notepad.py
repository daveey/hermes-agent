"""Per-job durable KV notepad (cursors, watermarks) carried across cron wake-ups; profile-local
Aurora storage scoped to the owning profile (shared with the executions ledger).

Caps are a documented contract: ``MAX_VALUE_BYTES`` (16 KB per value, UTF-8) and
``MAX_JOB_TOTAL_BYTES`` (64 KB per job, key+value). Oversized writes raise ``ValueError`` and leave
the store untouched — the notepad is prompt-injected each run. Write path is the CLI
(``hermes cron notepad <job_id> set ...``) via the terminal tool; no model tool is added.
"""

from __future__ import annotations

import threading
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator, Optional

from cron.storage import connect_primary, transaction
from cron.storage.connection import Connection
from hermes_constants import get_hermes_home
from hermes_time import now as _hermes_now

# Optional test override. Production resolves the path at transaction time so multiplexed profile
# ticks (set_hermes_home_override) cannot leak one profile's notepad rows into the import-time home
# — and remove_job's clear_notepad cannot wipe the wrong profile's DB.
# Same pattern as cron/executions.py. See #86519.
NOTEPAD_FILE: Optional[Path] = None
MAX_VALUE_BYTES = 16 * 1024
MAX_KEY_CHARS = 128
MAX_JOB_TOTAL_BYTES = 64 * 1024
_lock = threading.RLock()


def _current_notepad_file() -> Path:
    return NOTEPAD_FILE or (get_hermes_home().resolve() / "cron" / "notepad.db")


def _connect() -> Connection:
    return connect_primary(_current_notepad_file())


@contextmanager
def _transaction() -> Iterator[Connection]:
    with _lock, transaction(_connect()) as conn:
        yield conn


def _validate(job_id: str, key: str, value: str) -> None:
    if not str(job_id):
        raise ValueError("job_id must be non-empty")
    if not key:
        raise ValueError("key must be non-empty")
    if len(key) > MAX_KEY_CHARS:
        raise ValueError(f"key too long (max {MAX_KEY_CHARS} characters)")
    if len(value.encode("utf-8")) > MAX_VALUE_BYTES:
        raise ValueError(f"value too large (max {MAX_VALUE_BYTES} bytes per key)")


def set_note(job_id: str, key: str, value: str) -> dict[str, Any]:
    """Upsert one key. Raises ValueError when a size cap would be exceeded."""
    job_id, key, value = str(job_id), str(key), str(value)
    _validate(job_id, key, value)
    now = _hermes_now().isoformat()
    with _transaction() as conn:
        entry_bytes = len(key.encode("utf-8")) + len(value.encode("utf-8"))
        # The budget check and write share one server-owned transaction and the
        # scope writer lock, including across processes. No HTTP tx handle survives.
        row = _run_one(
            conn,
            """INSERT INTO cron_notepad (job_id, key, value, updated_at)
               SELECT ?, ?, ?, ? WHERE
                 (SELECT COALESCE(SUM(LENGTH(CAST(key AS BLOB))
                   + LENGTH(CAST(value AS BLOB))), 0)
                  FROM cron_notepad WHERE job_id=? AND key<>?) + ? <= ?
               ON CONFLICT(job_id, key)
               DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at
               RETURNING job_id""",
            (job_id, key, value, now, job_id, key, entry_bytes, MAX_JOB_TOTAL_BYTES),
        ).fetchone()
        if row is None:
            raise ValueError(
                f"notepad full: job '{job_id}' would exceed "
                f"{MAX_JOB_TOTAL_BYTES} bytes total; delete unused keys first"
            )
    return {"job_id": job_id, "key": key, "value": value, "updated_at": now}


def _run_one(conn: Connection, sql: str, parameters=(), *, read_only: bool = False):
    from cron.storage import run_one

    return run_one(conn, sql, parameters, read_only=read_only)


def get_note(job_id: str, key: str) -> Optional[str]:
    with _transaction() as conn:
        row = _run_one(
            conn,
            "SELECT value FROM cron_notepad WHERE job_id=? AND key=?",
            (str(job_id), str(key)),
            read_only=True,
        ).fetchone()
    return None if row is None else row["value"]


def delete_note(job_id: str, key: str) -> bool:
    with _transaction() as conn:
        cur = _run_one(
            conn,
            "DELETE FROM cron_notepad WHERE job_id=? AND key=?",
            (str(job_id), str(key)),
            read_only=False,
        )
    return cur.rowcount > 0


def list_notes(job_id: str) -> list[dict[str, Any]]:
    """All entries for one job, sorted by key."""
    with _transaction() as conn:
        rows = _run_one(
            conn,
            "SELECT job_id, key, value, updated_at FROM cron_notepad "
            "WHERE job_id=? ORDER BY key",
            (str(job_id),),
            read_only=True,
        ).fetchall()
    return [dict(row) for row in rows]


def clear_notepad(job_id: str) -> int:
    """Delete every key for one job in its activated Aurora scope. Returns row count."""
    with _transaction() as conn:
        cur = _run_one(
            conn,
            "DELETE FROM cron_notepad WHERE job_id=?",
            (str(job_id),),
            read_only=False,
        )
    return cur.rowcount


def render_notepad_section(job_id: str) -> str:
    """Render a job's notepad as a prompt section. An empty notepad MUST return '' so jobs that
    never use the feature get a byte-identical prompt (prompt-cache + drift safety)."""
    try:
        notes = list_notes(job_id)
    except Exception:
        return ""
    if not notes:
        return ""
    lines = [f"- {note['key']}: {note['value']}" for note in notes]
    return (
        "## Job notepad (persistent across runs)\n"
        "This durable scratchpad survives between scheduled runs of this "
        "job. Update it via the CLI, e.g.:\n"
        f"`hermes cron notepad {job_id} set <key> <value>` "
        f"(also: get/delete/list; `hermes cron notepad {job_id} delete "
        "<key>` removes an entry).\n\n" + "\n".join(lines) + "\n\n"
    )
