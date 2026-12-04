"""Synthetic proc trees only; no fixture PID can resolve to a host process."""
from __future__ import annotations

import os
from pathlib import Path

import pytest

from hermes_cli import machine_persistent_jobs as jobs

pytestmark = pytest.mark.platforms('linux')


def process(root, pid, *, group='/user.slice/app.slice/test.service', cwd='/elsewhere',
            argv=(b'python',), state='S', flags=0, start=101):
    base = root / str(pid)
    base.mkdir(parents=True)
    fields = [state, '1', '1', '1', '0', '0', str(flags), *(['0'] * 12), str(start)]
    (base / 'stat').write_text(f'{pid} (a tricky ) process) ' + ' '.join(fields))
    (base / 'cgroup').write_text('0::' + group + '\n')
    (base / 'cmdline').write_bytes(b'\0'.join(argv) + b'\0')
    (base / 'cwd').symlink_to(cwd)
    return base


def scan(root, **kwargs):
    return jobs.census(root, uid=os.getuid(), observer_pid=99999999, **kwargs)


@pytest.mark.parametrize('group', [
    '/user.slice/app.slice/hermes-slot-run.scope',
    '/system.slice/hermes-slot-run.scope/child/grandchild',
    '/user.slice/hermes.slice/hermes-kanban-abc.slice/child.scope',
])
def test_slot_scope_descendants_count_even_for_foreign_uid(tmp_path, group):
    process(tmp_path, 71, group=group)
    result = jobs.census(tmp_path, uid=os.getuid() + 1, observer_pid=99999999)
    assert result.complete and result.count == 1
    assert dict(result.classes) == {'slot_scope': 1}


@pytest.mark.parametrize('cwd,kind', [
    ('/tmp/hermes-work/run/work', 'workspace'),
    ('/tmp/hermes-work/run (deleted)', 'workspace'),
    ('/tmp/hermes-work-foreign/run', 'unscoped'),
    ('/elsewhere', 'unscoped'),
])
def test_workspace_boundaries_and_detached_work(tmp_path, cwd, kind):
    process(tmp_path, 71, cwd=cwd)
    result = scan(tmp_path)
    assert result.complete and result.count == 1
    assert dict(result.classes) == {kind: 1}


@pytest.mark.parametrize('argv', [
    (b'/usr/bin/ssh', b'-N', b'hub-read'),
    (b'ssh', b'-M', b'example.com'),
    (b'ssh', b'-oControlMaster=auto', b'example.com'),
    (b'ssh', b'-o', b'ControlMaster=yes', b'example.com'),
])
def test_lone_control_master_is_classified_not_dropped(tmp_path, argv):
    process(tmp_path, 71, argv=argv)
    result = scan(tmp_path)
    assert result.complete and result.count == 1
    assert dict(result.classes) == {'ssh_control_master': 1}


def test_empty_argv_zombie_and_kernel_thread_are_distinct(tmp_path):
    process(tmp_path, 71, argv=())
    process(tmp_path, 72, state='Z', argv=())
    process(tmp_path, 73, flags=0x00200000, argv=())
    result = scan(tmp_path)
    assert result.complete and result.count == 2
    assert dict(result.classes) == {'unscoped': 1, 'zombie': 1}


def test_observer_only_exempts_exact_pid_and_foreign_non_slot_excluded(tmp_path):
    process(tmp_path, 71)
    process(tmp_path, 72)
    assert jobs.census(tmp_path, uid=os.getuid(), observer_pid=71).count == 1
    assert jobs.census(tmp_path, uid=os.getuid() + 1, observer_pid=71).count == 0


@pytest.mark.parametrize('name', ['stat', 'cgroup', 'cmdline', 'cwd'])
def test_partial_metadata_is_unknown_not_exit(tmp_path, name):
    base = process(tmp_path, 71)
    (base / name).unlink()
    result = scan(tmp_path)
    assert not result.complete and result.count == (1 if name in ('cmdline', 'cwd') else 0)
    assert result.errors


def test_permission_failure_does_not_erase_other_positive_work(tmp_path, monkeypatch):
    process(tmp_path, 71)
    process(tmp_path, 72)
    original = Path.read_text

    def read(path, *args, **kwargs):
        if path == tmp_path / '71' / 'cgroup':
            raise PermissionError('controlled unreadable entry')
        return original(path, *args, **kwargs)

    monkeypatch.setattr(Path, 'read_text', read)
    result = scan(tmp_path)
    assert not result.complete and result.count == 1
    assert result.errors == ('71: PermissionError',)


def test_pid_reuse_is_unknown(tmp_path, monkeypatch):
    process(tmp_path, 71)
    identities = iter([(71, 'S', 0, 1), (71, 'S', 0, 2)])
    monkeypatch.setattr(jobs, '_process', lambda _: next(identities))
    result = scan(tmp_path)
    assert not result.complete and result.count == 0


def test_exit_during_scan_is_not_unknown(tmp_path, monkeypatch):
    base = process(tmp_path, 71)

    def gone(_):
        for item in base.iterdir():
            item.unlink()
        base.rmdir()
        raise FileNotFoundError

    monkeypatch.setattr(jobs, '_cgroup', gone)
    result = scan(tmp_path)
    assert result.complete and result.count == 0


@pytest.mark.parametrize('kind', ['absent', 'empty', 'invalid-group', 'malformed-stat'])
def test_unavailable_or_malformed_census_is_unknown(tmp_path, kind):
    root = tmp_path / 'proc'
    if kind != 'absent':
        root.mkdir()
    if kind in ('invalid-group', 'malformed-stat'):
        base = process(root, 71)
        name = 'cgroup' if kind == 'invalid-group' else 'stat'
        (base / name).write_text('invalid')
    result = scan(root)
    assert not result.complete and result.count == 0


@pytest.mark.parametrize('complete', [True, False])
def test_empty_scan_never_advertises_zero_without_enforcement(monkeypatch, complete):
    monkeypatch.setattr(jobs, 'census', lambda: jobs.Census(0, complete, (), ()))
    assert jobs.collect() == {}


def test_positive_lower_bound_and_no_restamping_after_slow_scan(monkeypatch):
    clock = [100.0]
    monkeypatch.setattr(jobs.time, 'time', lambda: clock[0])
    monkeypatch.setattr(jobs, 'census', lambda: jobs.Census(2, False, (), ('unreadable',)))
    assert jobs.collect() == {'persistent_jobs': 2, 'persistent_jobs_at_ms': 100000}

    def slow():
        clock[0] += 3
        return jobs.Census(2, True, (), ())

    monkeypatch.setattr(jobs, 'census', slow)
    assert jobs.collect() == {}


@pytest.mark.parametrize('count,stamp', [
    (0, 100000),
    (True, 100000), (-1, 100000), (100001, 100000), (1, True),
    (1, 0), (1, 100001), (1, 97999), (1, None), (None, 100000),
])
def test_invalid_pair_dropped_atomically(monkeypatch, count, stamp):
    monkeypatch.setattr(jobs.time, 'time', lambda: 100.0)
    sample = {'persistent_jobs': count, 'persistent_jobs_at_ms': stamp, 'other': 4}
    assert jobs.fresh(sample) == {'other': 4}
    assert sample['persistent_jobs'] is count


def test_fresh_valid_pair_preserved_without_aliasing(monkeypatch):
    monkeypatch.setattr(jobs.time, 'time', lambda: 100.0)
    sample = {'persistent_jobs': 1, 'persistent_jobs_at_ms': 98000}
    result = jobs.fresh(sample)
    assert result == sample and result is not sample
