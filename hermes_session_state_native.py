"""Native leases enqueue session-state reads; no database I/O on watch threads. [daveey]"""
from __future__ import annotations

from pathlib import Path

from hermes_cli.fact_source_watch import NativeSourceWatch


class SourceLease:
    """Arm before capture, and preserve hints received during a capture/rearm."""

    # A busy board commits many times a second. Hints inside this window share one
    # trailing capture, so a write storm costs no more than the tick it replaced.
    MIN_CAPTURE_GAP_S = 0.1

    def __init__(self, store, source, coverage):
        self.store, self.source, self.coverage = store, source, coverage
        self._watch = None
        self._key = None
        self._closed = False
        self._captured_at = None
        # Retry work must run through the lease, so coverage is checked first.
        source_invalidate = getattr(source, 'set_invalidator', None)
        if source_invalidate is not None:
            source_invalidate(self.invalidate)
        self.invalidate()

    def invalidate(self, *, delay=0):
        if self._closed:
            return
        captured = self._captured_at
        if captured is not None:
            delay = max(delay, captured + self.MIN_CAPTURE_GAP_S - self.store._clock())
        self.store.invalidate_source(self, delay=delay)

    def __call__(self):
        if self._closed:
            return
        self._captured_at = self.store._clock()
        paths, directories = self.coverage()
        key = (tuple(sorted(set(map(Path, paths)))), tuple(sorted(set(map(Path, directories)))))
        if key != self._key:
            replacement = NativeSourceWatch(key[0], self.invalidate, directories=key[1])
            previous = self._watch
            # A failed close must retain custody of both leases for retry/stop.
            try:
                if previous is not None:
                    previous.close()
            except BaseException:
                replacement.close()
                raise
            self._watch, self._key = replacement, key
        self._watch.check()
        self.source()

    def close(self):
        self._closed = True
        if self._watch is not None:
            self._watch.close()
            self._watch = None


def lease(store, source, coverage, *, native=None):
    """Native lease on Linux. Elsewhere (a macOS desktop serve) there is no native
    adapter, so the source keeps its previous worker-tick capture."""
    import sys

    if sys.platform.startswith('linux') if native is None else native:
        return SourceLease(store, source, coverage)
    store.add_tick(source)
    return source


def board_coverage(watcher):
    """Directory membership is a discovery hint; file hints gate semantic reads."""
    from hermes_cli.kanban_db import kanban_home

    root = Path(kanban_home())
    directories = {root, root / 'sync-shadow'}
    if root.is_dir():
        directories.update(p for p in root.iterdir() if p.is_dir() and not p.name.startswith('.'))
    paths = {*watcher._boards().values(), *watcher._replicas(), root / 'origin-ledger.db'}
    return paths, directories
