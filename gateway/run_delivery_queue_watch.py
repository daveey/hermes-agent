"""Wake the restart-safe cron delivery drain when a worker writes the queue (#117307).

A restart-safe worker runs its job outside the gateway, queues the final send in
``cron/deliveries.db`` and polls that row once a second; the gateway drained the
queue only on its housekeeping tick, so a turn that ended in 8 s reached the user
a minute later. Between ticks the housekeeping thread stats SQLite queue files
(and their WALs), or observes pending delivery keys through the read-only primary
bridge. It drains on change; the tick's own drain remains the fallback.
"""

from __future__ import annotations

import logging
import os
import sqlite3
import time
from pathlib import Path
from typing import Callable, Iterable, Optional

# How often the housekeeping thread looks at the queue file between its ticks.
DELIVERY_QUEUE_WATCH_SECONDS = 1.0
# Remote Aurora primary polls hit the control plane over HTTP; 3s still wakes well
# inside the 60s housekeeping tick while cutting idle /exec traffic by 3x.
REMOTE_DELIVERY_QUEUE_WATCH_SECONDS = 3.0
DRAIN_LABEL = "Cron durable delivery queue drain"


class DeliveryQueueWatch:
    """Stamp-compare every served profile's queue file; ``drain`` when a stamp moved.

    The watch never resets itself after draining: the drain's own status writes
    move the stamp once more and cost one empty pass, after which the stamp is
    stable, while a worker that enqueued during the drain still moves it again.
    """

    def __init__(self, homes: Callable[[], Iterable[Optional[Path]]], drain: Callable[[], None]) -> None:
        self._homes = homes
        self.drain = drain
        self._served: list = list(homes())
        self._remote_stamps: dict[str, tuple[str, ...]] = {}
        self._home_stamps: dict[str, tuple] = {}
        self._seen = None
        self.changed()

    def refresh_homes(self) -> None:
        """Re-resolve the served profiles once per tick (a directory read under multiplex),
        not on every poll; a profile that appears mid-interval is drained by the tick itself."""
        self._served = list(self._homes())

    def _stamp(self) -> tuple:
        from cron.delivery_queue import queue_path
        from cron.storage import connect_primary

        stamps = []
        remote = {}
        for home in self._served:
            path = queue_path(home)
            try:
                primary = connect_primary(path, home=home)
            except sqlite3.Error:
                # A malformed or unreadable activation receipt closes only this
                # home.  Do not let one profile suppress healthy homes below it.
                logging.getLogger(__name__).debug(
                    "Cron primary queue selection unavailable for home", exc_info=True)
                stamps.append(self._home_stamps.get(str(path), ("unavailable", str(path))))
                continue
            if primary is not None:
                scope = primary.config.scope
                try:
                    # Remote writers never touch SQLite stamps. Pending keys, not terminal
                    # history or a process-local data_version, identify work across CP replicas.
                    keys = primary.pending_delivery_keys()
                except sqlite3.Error:
                    # A failed observation is not an empty queue. Keep the prior stamp and
                    # continue watching healthy homes; the ordinary tick reports drain errors.
                    keys = self._remote_stamps.get(scope, ())
                    logging.getLogger(__name__).debug("Cron primary queue watch unavailable", exc_info=True)
                finally:
                    primary.close()
                remote[scope] = keys
                stamp = (scope, keys)
                self._home_stamps[str(path)] = stamp
                stamps.append(stamp)
                continue
            for candidate in (path, path.with_name(path.name + "-wal")):
                try:
                    info = os.stat(candidate)
                except OSError:
                    continue
                stamps.append((str(candidate), info.st_mtime_ns, info.st_size))
        self._remote_stamps = remote
        return tuple(stamps)

    @property
    def has_remote_primary(self) -> bool:
        return bool(self._remote_stamps)

    def changed(self) -> bool:
        try:
            current = self._stamp()
        except sqlite3.Error:
            # Invalid activation is a closed store, not permission to reopen SQLite or
            # terminate unrelated gateway housekeeping. Keep the last observation.
            logging.getLogger(__name__).debug("Cron queue selection unavailable", exc_info=True)
            return False
        if self._seen is None:
            self._seen = current
            return False
        if current == self._seen:
            return False
        self._seen = current
        return True


def wait_for_next_tick(stop_event, interval: float, watch: Optional[DeliveryQueueWatch], chore) -> None:
    """Sleep one housekeeping interval, draining the worker queue the moment it changes."""
    if watch is None:
        stop_event.wait(timeout=interval)
        return
    watch.refresh_homes()
    deadline = time.monotonic() + interval
    while True:
        remaining = max(0.0, deadline - time.monotonic())
        poll_interval = (
            REMOTE_DELIVERY_QUEUE_WATCH_SECONDS
            if watch.has_remote_primary
            else DELIVERY_QUEUE_WATCH_SECONDS
        )
        if stop_event.wait(timeout=min(remaining, poll_interval)):
            return
        if watch.changed():
            chore(DRAIN_LABEL, watch.drain)
        if time.monotonic() >= deadline:
            return
