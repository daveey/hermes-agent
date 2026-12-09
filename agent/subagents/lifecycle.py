"""One delegation's process reservation and external strict-restart activity marker."""

from __future__ import annotations

import threading
from pathlib import Path

from hermes_cli import backend_retirement
from tui_gateway.turn_marker import clear_turn_marker, record_delegation_start


def transcript_progress(paths: dict[str, str]) -> tuple:
    """Only appended transcript bytes renew a detached unit's progress clock."""
    sizes = []
    for key, path in sorted(paths.items()):
        try:
            sizes.append((key, Path(path).stat().st_size))
        except OSError:
            sizes.append((key, None))
    return tuple(sizes)


class DelegationWork:
    """Released by the real worker, or after the stall monitor publishes abandonment.

    A Python thread cannot be killed. The latter is a bounded, reported loss of
    protection, not proof that a stuck runner has exited. A late return must not
    release another worker's reservation.
    """

    def __init__(self, home: Path, delegation_id: str):
        self._home = home
        self._fence = backend_retirement.retirement
        self._lock = threading.Lock()
        self._released = False
        if not self._fence.acquire():
            raise RuntimeError("backend is retiring; reconnect to continue")
        try:
            self._key = record_delegation_start(home, delegation_id)
        except BaseException:
            self._fence.release()
            raise

    def release(self) -> None:
        with self._lock:
            if self._released:
                return
            clear_turn_marker(self._home, self._key, owner_only=True)
            self._fence.release()
            self._released = True
