"""Per-physical-holder write ordering without retries or a background lifetime.

Submission is synchronous, but accepted writes have tickets so observations can
wait for every prior submission. The shared repository is owned by the backend,
not by an ephemeral store handle. No unknown outcome is replayed.
"""
from __future__ import annotations

from contextlib import contextmanager
import threading


class UsageOrder:
    def __init__(self):
        self._condition = threading.Condition()
        self._accepted = 0
        self._completed = 0
        self._failed = False

    @contextmanager
    def submission(self):
        with self._condition:
            ticket = self._accepted
            self._accepted += 1
            self._condition.wait_for(lambda: self._completed == ticket)
        acknowledged = False
        try:
            yield
            acknowledged = True
        finally:
            with self._condition:
                self._failed |= not acknowledged
                self._completed += 1
                self._condition.notify_all()

    def flush(self, timeout):
        with self._condition:
            target = self._accepted
            drained = self._condition.wait_for(lambda: self._completed >= target, timeout=max(0., float(timeout)))
            return drained and not self._failed
