"""At-most-once dispatch for optional background work, not primary-turn retries."""

from __future__ import annotations

import json
import os
import threading
from pathlib import Path
from typing import Callable, TypeVar

from hermes_cli.auth import _file_lock
from utils import atomic_json_write

_Result = TypeVar("_Result")
_STATUSES = frozenset({"pending", "completed", "cancelled"})


class AuxCallGuard:
    """A durable, caller-owned journal scoped to one session AND auxiliary task.

    Reuse the same path and stable turn ID across reloads. Construction cancels
    unresolved reservations; it never resumes them. Keep all receipts (including
    completed/cancelled ones) for the session lifetime, otherwise an old turn can
    be billed again. The journal contains identifiers/status only, never context
    or model output. Unreadable/corrupt state and failed writes fail closed.
    The filesystem must support opening and syncing directories; unsupported
    platforms/filesystems refuse dispatch rather than weaken durability.

    ``run(turn_id, callback)`` calls a synchronous, eager callback at most once.
    Its own internal provider retries are the callback's responsibility. This
    guard intentionally does not alter ``call_llm`` or primary-turn retry policy.
    A reload overlapping a live call conservatively cancels/discards its result.
    """

    def __init__(self, state_path: str | Path):
        self.path = Path(state_path).resolve()
        self._holder = threading.local()
        with self._lock():
            state = self._read()
            pending = [record for record in state.values() if record["status"] == "pending"]
            if pending:
                for record in pending:
                    record["status"] = "cancelled"
                self._write(state)

    def _lock(self):
        # The existing cross-platform kernel lock serializes both threads and
        # processes; it is held only during receipt transactions, never network I/O.
        return _file_lock(self.path.with_name(self.path.name + ".lock"), self._holder, 10,
                          "Timed out waiting for auxiliary call journal")

    def _read(self) -> dict[str, dict[str, str]]:
        try:
            state = json.loads(self.path.read_text(encoding="utf-8-sig"))
        except FileNotFoundError:
            return {}
        if not isinstance(state, dict):
            raise ValueError("Invalid auxiliary call journal")
        for turn, record in state.items():
            if (not turn or not isinstance(record, dict) or record.get("turn") != turn
                    or not isinstance(record.get("status"), str)
                    or record.get("status") not in _STATUSES):
                raise ValueError("Invalid auxiliary call receipt")
        return state

    def _write(self, state: dict[str, dict[str, str]]) -> None:
        atomic_json_write(self.path, state, mode=0o600)
        # The shared writer's directory sync is best-effort. Billing needs a
        # strict publication boundary, including any parents the lock created.
        for directory in self.path.parents:
            fd = os.open(directory, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
            try:
                os.fsync(fd)
            finally:
                os.close(fd)

    def _reserve(self, turn_id: str) -> bool:
        if not isinstance(turn_id, str) or not turn_id:
            raise ValueError("An auxiliary call requires a nonempty stable turn ID")
        with self._lock():
            state = self._read()
            if turn_id in state:
                return False
            state[turn_id] = {"turn": turn_id, "status": "pending"}
            self._write(state)
        return True

    def _finish(self, turn_id: str, status: str) -> bool:
        with self._lock():
            state = self._read()
            if state[turn_id]["status"] != "pending":
                return False
            state[turn_id]["status"] = status
            self._write(state)
        return True

    def run(self, turn_id: str, callback: Callable[[], _Result]) -> _Result | None:
        """Persist pending BEFORE callback; skip any previously attempted turn.

        Ordinary failures cancel the receipt and propagate. Process death leaves
        pending for startup recovery. A failed terminal write leaves the durable
        reservation intact, so uncertain completion never permits a second call.
        """
        if not self._reserve(turn_id):
            return None
        try:
            result = callback()
        except Exception:
            self._finish(turn_id, "cancelled")
            raise
        return result if self._finish(turn_id, "completed") else None
