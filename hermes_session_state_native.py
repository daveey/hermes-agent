"""Native leases enqueue session-state reads; no database I/O on watch threads. [daveey]"""
from __future__ import annotations

import logging
from pathlib import Path

from hermes_cli.fact_source_watch import NativeSourceWatch

_log = logging.getLogger(__name__)


class SourceLease:
    """Arm before capture, and preserve hints received during a capture/rearm."""

    # A busy board commits many times a second. Hints inside this window share one
    # trailing capture, so a write storm costs no more than the tick it replaced.
    MIN_CAPTURE_GAP_S = 0.1
    # Without coverage (inotify watch or instance limit) nothing hints: the source is
    # captured on this deadline until a watch can be armed again.
    UNCOVERED_RETRY_S = 1.0

    def __init__(self, store, source, coverage):
        self.store, self.source, self.coverage = store, source, coverage
        self._watch = None
        self._key = None
        self._closed = False
        self._captured_at = None
        self._uncovered = False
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
            # Elapsed time, never the wall clock: a clock step must not defer a hint.
            delay = max(delay, captured + self.MIN_CAPTURE_GAP_S - self.store._elapsed())
        self.store.invalidate_source(self, delay=delay)

    def _arm(self):
        paths, directories = self.coverage()
        key = (tuple(sorted(set(map(Path, paths)))), tuple(sorted(set(map(Path, directories)))))
        if key != self._key:
            replacement = NativeSourceWatch(key[0], self.invalidate, members=key[1])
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

    def __call__(self):
        if self._closed:
            return
        self._captured_at = self.store._elapsed()
        try:
            self._arm()
        except OSError:
            # The read below does not depend on hints; only its timing does.
            if not self._uncovered:
                _log.warning('session state source has no native coverage; capturing every %.0f s',
                             self.UNCOVERED_RETRY_S, exc_info=True)
            self._uncovered = True
            self.store.invalidate_source(self, delay=self.UNCOVERED_RETRY_S)
        else:
            if self._uncovered:
                _log.info('session state source native coverage restored')
            self._uncovered = False
        self.source()

    def close(self):
        self._closed = True
        if self._watch is not None:
            self._watch.close()
            self._watch = None


def lease(store, source, coverage, *, native=None):
    """Native lease on Linux. Elsewhere (a macOS desktop serve), or where the kernel
    lock table cannot be read, a stat is no change key: the source keeps its
    worker-tick capture and the ``data_version`` key."""
    import sys

    from hermes_cli import sqlite_commit_probe

    if native is None:
        native = sys.platform.startswith('linux') and sqlite_commit_probe.available()
    if native:
        return SourceLease(store, source, coverage)
    store.add_tick(source)
    return source


def board_coverage(watcher):
    """Directory membership is a discovery hint; file hints gate semantic reads."""
    from hermes_cli.kanban_db import boards_root, kanban_home
    from hermes_cli.kanban_db_sync import SHADOW_DIR

    # Only where a board or replica file can appear: <root>/kanban/boards/<slug>/kanban.db and
    # <root>/kanban/sync-shadow/*.db. <root> is the whole Hermes home (logs, run, sessions, auth
    # rewrites): watching it and its children turned unrelated file churn into board captures.
    root = Path(kanban_home())
    boards = Path(boards_root())
    directories = set()
    for wanted in (boards, root / 'kanban' / SHADOW_DIR):
        # An absent directory cannot be watched: its nearest existing ancestor (never above the
        # root) hints its creation, and the capture that hint queues re-arms on the new key.
        while not wanted.is_dir() and wanted != root and root in wanted.parents:
            wanted = wanted.parent
        directories.add(wanted)
    if boards.is_dir():
        directories.update(p for p in boards.iterdir() if p.is_dir() and not p.name.startswith('.'))
    # The default board is named even while absent, so its creation hints without the root's membership.
    paths = {root / 'kanban.db', *watcher._boards().values(), *watcher._replicas(), *watcher._listing_sources()}
    return paths, directories
