"""Board coverage names only where boards and replicas live; unrelated home churn is no hint. [daveey]"""
from __future__ import annotations

import sys
import time

import pytest

from tests.waiting import wait_until

linux = pytest.mark.skipif(not sys.platform.startswith('linux'), reason='Linux native notification boundary')


class _Source:
    def __init__(self, boards=(), replicas=(), listing=()):
        self._b, self._r, self._l = dict(boards), list(replicas), list(listing)

    def _boards(self):
        return self._b

    def _replicas(self):
        return self._r

    def _listing_sources(self):
        return self._l


def _coverage(source=None):
    from hermes_session_state_native import board_coverage

    paths, directories = board_coverage(source or _Source())
    return set(paths), set(directories)


def test_membership_covers_board_and_replica_directories_only(kanban_root):
    boards, shadow = kanban_root / 'kanban' / 'boards', kanban_root / 'kanban' / 'sync-shadow'
    for directory in (boards / 'alpha', boards / '.staging', shadow, kanban_root / 'logs', kanban_root / 'run',
                      kanban_root / 'kanban' / 'evidence'):
        directory.mkdir(parents=True)
    paths, directories = _coverage()
    assert directories == {boards, boards / 'alpha', shadow}, (
        'the Hermes home, its unrelated children and non-board kanban directories are not board membership')
    assert kanban_root / 'kanban.db' in paths, 'the default board is named while absent'


def test_absent_board_directories_are_discovered_from_nearest_ancestor(kanban_root):
    _paths, directories = _coverage()
    assert directories == {kanban_root}, 'nothing below the root exists yet'
    (kanban_root / 'kanban').mkdir()
    _paths, directories = _coverage()
    assert directories == {kanban_root / 'kanban'}
    (kanban_root / 'kanban' / 'boards').mkdir()
    _paths, directories = _coverage()
    assert directories == {kanban_root / 'kanban' / 'boards', kanban_root / 'kanban'}, (
        'the replica directory is still absent: its parent keeps hinting its creation')


def test_coverage_names_the_sources_the_watcher_reads(kanban_root, tmp_path):
    board, replica, ledger = tmp_path / 'b' / 'kanban.db', tmp_path / 'r.db', tmp_path / 'origin-ledger.db'
    paths, _directories = _coverage(_Source({'b': board}, [replica], [ledger]))
    assert {board, replica, ledger} <= paths


def test_listing_source_is_the_projected_origin_ledger():
    from hermes_constants import get_hermes_home
    from hermes_session_state_events import BoardWatcher

    assert BoardWatcher._listing_sources() == [get_hermes_home() / 'kanban' / 'origin-ledger.db']


@linux
def test_unnamed_member_child_hints_without_losing_coverage(tmp_path):
    from hermes_cli.annotation_file_events import FileEvents

    members = tmp_path / 'boards'
    members.mkdir()
    with FileEvents() as watch:
        watch.replace((tmp_path / 'board.db',), members=(members,))
        (members / 'new-board').mkdir()
        assert watch.wait(2), 'a new child is a discovery hint'
        assert not watch.coverage_lost, 'every installed watch is intact after an unnamed child appears'
        (members / 'new-board').rmdir()
        assert watch.wait(2) and not watch.coverage_lost
        (tmp_path / 'board.db').write_bytes(b'created')
        assert watch.wait(2)
        assert watch.coverage_lost, 'creation of a named path still refreshes coverage'


@linux
def test_named_ancestor_inside_member_directory_still_refreshes_coverage(tmp_path):
    from hermes_cli.annotation_file_events import FileEvents

    members = tmp_path / 'boards'
    members.mkdir()
    with FileEvents() as watch:
        watch.replace((members / 'later' / 'kanban.db',), members=(members,))
        (members / 'later').mkdir()
        assert watch.wait(2)
        assert watch.coverage_lost, 'a created ancestor of a named file needs its own watch'


@linux
def test_removed_member_directory_loses_coverage(tmp_path):
    from hermes_cli.annotation_file_events import FileEvents

    members = tmp_path / 'boards'
    members.mkdir()
    with FileEvents() as watch:
        watch.replace((tmp_path / 'board.db',), members=(members,))
        members.rmdir()
        assert watch.wait(2)
        assert watch.coverage_lost


@linux
def test_member_churn_hints_without_reinstalling_watches(tmp_path, monkeypatch):
    from hermes_cli.annotation_file_events import FileEvents
    from hermes_cli.fact_source_watch import NativeSourceWatch

    members = tmp_path / 'boards'
    members.mkdir()
    installs, hints = [], []
    original = FileEvents.replace

    def counted(self, *args, **kwargs):
        installs.append(self)
        return original(self, *args, **kwargs)

    monkeypatch.setattr(FileEvents, 'replace', counted)
    watch = NativeSourceWatch((tmp_path / 'board.db',), lambda: hints.append(time.monotonic()), members=(members,))
    try:
        assert wait_until(lambda: installs, timeout=2), 'coverage must install before churn'
        baseline = len(installs)
        for index in range(12):
            (members / f'child-{index}').write_bytes(b'')
            (members / f'child-{index}').unlink()
        assert wait_until(lambda: hints, timeout=2), 'membership changes still hint'
        watch._owner.submit(lambda: None).wait()
        assert len(installs) == baseline, 'membership churn must not replace inotify coverage'
    finally:
        watch.close()
