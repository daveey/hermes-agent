"""Profile-owned Discord recovery ledger backed by Aurora document CAS."""

from __future__ import annotations

import datetime as dt
import logging
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from hermes_constants import assert_named_profile_home_live, get_hermes_home
from persistence import CapabilityUnsupported
from persistence_assembly import open_coordination_document

logger = logging.getLogger(__name__)

_DB_FILENAME = "discord_message_recovery.db"
_RETENTION_DAYS = 30


@dataclass(frozen=True)
class _Result:
    row: tuple | None = None

    def fetchone(self) -> tuple | None:
        return self.row


class _RecoveryOperations:
    """Map the Discord adapter's fixed callback statements to document operations."""

    def __init__(self, state: dict) -> None:
        self.messages = state["messages"]
        self.scans = state["scans"]
        self.cursors = state["cursors"]

    def execute(self, statement: str, params: tuple = ()) -> _Result:
        operation = _OPERATIONS.get(" ".join(statement.split()))
        if operation is None:
            raise CapabilityUnsupported("arbitrary Discord recovery SQL")
        return _Result(operation(self, *params))

    def cursor(self, channel_id):
        row = self.cursors.get(channel_id)
        return (row["last_message_id"],) if row is not None else None

    def advance_cursor(self, channel_id, last_message_id, updated_at):
        self.cursors[channel_id] = dict(last_message_id=last_message_id, updated_at=updated_at)

    def seen(self, message_id, channel_id, thread_id, parent_channel_id, author_id,
             created_at, status, updated_at, _conflict_status):
        row = self.messages.setdefault(message_id, {})
        previous_created_at = row.get("created_at")
        row.update(channel_id=channel_id, thread_id=thread_id, parent_channel_id=parent_channel_id,
                   author_id=author_id, created_at=created_at if previous_created_at is None else previous_created_at,
                   status=status, updated_at=updated_at)

    def attempt(self, status, dispatched, last_attempt_at, last_error, updated_at, message_id):
        row = self.messages.get(message_id)
        if row is not None:
            row.update(status=status, attempts=row.get("attempts", 0) + dispatched,
                       last_attempt_at=last_attempt_at, last_error=last_error, updated_at=updated_at)

    def processing(self, emoji_ack, updated_at, message_id):
        self.update_message(message_id, status="processing", emoji_ack=emoji_ack, updated_at=updated_at)

    def completed(self, updated_at, message_id):
        self.update_message(message_id, status="responded", replied=1, updated_at=updated_at)

    def incomplete(self, status, updated_at, message_id):
        row = self.messages.get(message_id)
        if row is not None:
            row.update(status="responded" if row["status"] == "responded" else status, updated_at=updated_at)

    def update_message(self, message_id, **fields):
        row = self.messages.get(message_id)
        if row is not None:
            row.update(fields)

    def response(self, message_id, status, replied, response_id, updated_at,
                 completed, _set_replied, _clear_outage, _updated_response_id, _conflict_timestamp):
        row = self.messages.setdefault(message_id, dict(status=status, replied=replied, outage_response=0))
        if completed:
            row.update(status="responded", replied=1, outage_response=0)
        if response_id is not None:
            row["response_message_id"] = response_id
        row["updated_at"] = updated_at

    def message_channel(self, message_id):
        row = self.messages.get(message_id)
        if row is None:
            return None
        thread = row.get("thread_id")
        return (row.get("channel_id") if thread is None else thread,)

    def message_fields(self, message_id, **fields):
        row = self.messages.get(message_id)
        if row is None:
            return None
        return tuple(row.get(key, default) for key, default in fields.items())

    def start_scan(self, scan_id, started_at, status, channels, window_seconds, limit_count):
        self.scans[scan_id] = dict(started_at=started_at, status=status, channels=channels,
                                   window_seconds=window_seconds, limit_count=limit_count)

    def finish_scan(self, completed_at, status, scanned, missed, dispatched, error, scan_id):
        row = self.scans.get(scan_id)
        if row is not None:
            row.update(completed_at=completed_at, status=status, scanned=scanned,
                       missed=missed, dispatched=dispatched, error=error)

    def prune(self, cutoff: str) -> None:
        for rows, timestamp in ((self.messages, "updated_at"), (self.cursors, "updated_at"),
                                (self.scans, "started_at")):
            expired = [key for key, row in rows.items() if (row.get("completed_at") or row[timestamp]) < cutoff]
            for key in expired:
                del rows[key]


# No SQL is evaluated or sent over the wire. The adapter still speaks these
# exact statements, so unsupported statements fail closed at that boundary.
_OPERATIONS = {
    'SELECT 1': lambda _ops: (1,),
    'SELECT last_message_id FROM discord_recovery_cursors WHERE channel_id=?': _RecoveryOperations.cursor,
    'INSERT INTO discord_recovery_cursors (channel_id, last_message_id, updated_at) VALUES (?, ?, ?) ON '
    'CONFLICT(channel_id) DO UPDATE SET last_message_id=excluded.last_message_id, '
    'updated_at=excluded.updated_at': _RecoveryOperations.advance_cursor,
    'SELECT status, updated_at FROM discord_messages WHERE message_id=?': lambda ops, key: ops.message_fields(key, status=None, updated_at=None),
    'INSERT INTO discord_messages (message_id, channel_id, thread_id, parent_channel_id, author_id, '
    'created_at, status, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?) ON CONFLICT(message_id) DO UPDATE '
    'SET channel_id=excluded.channel_id, thread_id=excluded.thread_id, '
    'parent_channel_id=excluded.parent_channel_id, author_id=excluded.author_id, '
    'created_at=COALESCE(discord_messages.created_at, excluded.created_at), status=?, '
    'updated_at=excluded.updated_at': _RecoveryOperations.seen,
    'UPDATE discord_messages SET status=?, attempts=attempts+?, last_attempt_at=?, last_error=?, '
    'updated_at=? WHERE message_id=?': _RecoveryOperations.attempt,
    "UPDATE discord_messages SET status='processing', emoji_ack=?, updated_at=? WHERE message_id=?": _RecoveryOperations.processing,
    "UPDATE discord_messages SET status='responded', replied=1, updated_at=? WHERE message_id=?": _RecoveryOperations.completed,
    "UPDATE discord_messages SET status=CASE WHEN status='responded' THEN status ELSE ? END, updated_at=? "
    'WHERE message_id=?': _RecoveryOperations.incomplete,
    'INSERT INTO discord_messages (message_id, status, replied, outage_response, response_message_id, '
    'updated_at) VALUES (?, ?, ?, 0, ?, ?) ON CONFLICT(message_id) DO UPDATE SET status=CASE WHEN ? THEN '
    "'responded' ELSE discord_messages.status END, replied=CASE WHEN ? THEN 1 ELSE "
    'discord_messages.replied END, outage_response=CASE WHEN ? THEN 0 ELSE '
    'discord_messages.outage_response END, response_message_id=COALESCE(?, response_message_id), '
    'updated_at=?': _RecoveryOperations.response,
    'SELECT COALESCE(thread_id, channel_id) FROM discord_messages WHERE message_id=?': _RecoveryOperations.message_channel,
    'SELECT status, replied, outage_response FROM discord_messages WHERE message_id=?': lambda ops, key: ops.message_fields(key, status=None, replied=0, outage_response=0),
    'SELECT attempts FROM discord_messages WHERE message_id=?': lambda ops, key: ops.message_fields(key, attempts=0),
    'INSERT OR REPLACE INTO discord_recovery_scans (scan_id, started_at, status, channels, '
    'window_seconds, limit_count) VALUES (?, ?, ?, ?, ?, ?)': _RecoveryOperations.start_scan,
    'UPDATE discord_recovery_scans SET completed_at=?, status=?, scanned=?, missed=?, dispatched=?, '
    'error=? WHERE scan_id=?': _RecoveryOperations.finish_scan,
}


class DiscordRecoveryStore:
    """Durable messages, cursors and scan history under the adapter's owning profile."""

    def __init__(self, hermes_home: Path | None = None) -> None:
        self._hermes_home = Path(hermes_home or get_hermes_home())

    def call(self, fn: Callable[[_RecoveryOperations], Any], default: Any = None) -> Any:
        cutoff = (dt.datetime.now(dt.UTC) - dt.timedelta(days=_RETENTION_DAYS)).isoformat()

        def reduce(state):
            operations = _RecoveryOperations(state)
            operations.prune(cutoff)
            return fn(operations)

        try:
            assert_named_profile_home_live(self._hermes_home)
            document = open_coordination_document(
                self._hermes_home, "discord.recovery.v1", {"messages": {}, "scans": {}, "cursors": {}},
                legacy_source=self._hermes_home / "gateway" / _DB_FILENAME,
            )
            try:
                return document.run(reduce)
            finally:
                document.close()
        except CapabilityUnsupported:
            raise
        except Exception as exc:  # health: allow BLE001 -- the adapter owns the fail-closed backfill default
            logger.warning("Discord recovery ledger unavailable: %s", exc)
            return default
