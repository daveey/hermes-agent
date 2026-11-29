"""One terminal scratch cannot consume the entire scheduled GC pass."""
import argparse
import json
import tarfile
import time

import pytest

from hermes_cli import kanban_ops
from hermes_cli import kanban_scratch_archive as sa
from hermes_cli import kanban_scratch_backoff as bo
from tests.hermes_cli import test_kanban_scratch_gc_archive as base

board = base.board
remote = base.remote


def test_many_repos_defer_with_backoff_and_gc_completes(board, remote, monkeypatch, capsys):
    tid, path = base._task(remote=remote, completed_at=base.OLD - 3600)
    _other, healthy = base._task(remote=remote)
    for i in range(12):
        base._run("clone", "-q", str(remote), str(path / f"repo-{i}"))
    tests = path / "pytest-of-worker" / "pytest-12"
    tests.mkdir(parents=True)
    base._run("clone", "-q", str(remote), str(tests / "nested"))
    original = sa._env
    calls = []
    from hermes_cli import kanban_scratch_archive_budget as budget
    from hermes_cli.git_budget import deadline_budget
    clock = [0.0]
    monkeypatch.setattr(budget, "deadline_budget", lambda seconds: deadline_budget(seconds, lambda: clock[0]))

    def slow(repo):
        calls.append(repo)
        # Deterministically spend the allowance during actual repository hardening.
        if repo.is_relative_to(path):
            clock[0] = 61.0
            budget.checkpoint()
        return original(repo)

    monkeypatch.setattr(sa, "_env", slow)

    started = time.monotonic()
    assert kanban_ops._cmd_gc(argparse.Namespace(
        event_retention_days=0, log_retention_days=0, worktree_retention_days=7,
        scratch_budget_seconds=10,
    )) == 0
    assert time.monotonic() - started < 10
    assert "GC complete" in capsys.readouterr().out
    assert path.exists() and (tests / "nested" / ".git").is_dir()
    assert not healthy.exists(), "a slow workspace must not prevent the next candidate from finishing"
    assert calls and not any("pytest-of-worker" in repo.parts for repo in calls)
    entries = json.loads(bo._path("default").read_text())["entries"]
    assert "archive budget exhausted" in entries[tid]["reason"]
    assert entries[tid]["retry_at"] > entries[tid]["last_at"]
    assert not base._archive(tid).exists()
    assert not list(base._archive(tid).parent.glob(tid + ".partial-*"))


@pytest.mark.parametrize("name", ["pytest-of-worker", "pytest-12"])
def test_pytest_repos_are_preserved_without_git_inspection(board, remote, monkeypatch, name):
    tid, path = base._task()
    nested = path / name / "nested"
    nested.parent.mkdir()
    base._run("clone", "-q", str(remote), str(nested))
    (nested / "local.txt").write_text("test evidence")

    def forbidden(*args, **kwargs):
        pytest.fail("pytest output must not invoke Git hardening")

    monkeypatch.setattr(sa, "_env", forbidden)
    assert base._gc() == 0
    assert not path.exists()
    payload = base._archive(tid) / sa.PAYLOAD_DIR
    with tarfile.open(payload / "tree.tar.gz") as archive:
        assert archive.extractfile(f"{name}/nested/local.txt").read() == b"test evidence"
        assert archive.getmember(f"{name}/nested/.git").isdir()


def test_unlimited_pass_places_no_cap_on_a_long_archive(monkeypatch):
    """A tree that needs more than any fixed cap must still archive when the pass has no allowance."""
    from hermes_cli import kanban_scratch_archive_budget as budget
    from hermes_cli.git_budget import deadline_budget
    clock = [0.0]
    monkeypatch.setattr(budget, "deadline_budget", lambda value: deadline_budget(value, lambda: clock[0]))

    @budget.bounded
    def probe():
        clock[0] = 100000.0
        budget.checkpoint()
        return budget.timeout(600)

    assert probe() == 600 and probe(budget_seconds=None) == 600
    assert budget.timeout(600) == 600


@pytest.mark.parametrize("seconds, expected", [(5, 5), (120, 120), (0, 0)])
def test_archive_allowance_is_bounded_and_context_is_restored(monkeypatch, seconds, expected):
    from hermes_cli import kanban_scratch_archive_budget as budget
    from hermes_cli.git_budget import deadline_budget
    clock = [0.0]
    monkeypatch.setattr(budget, "deadline_budget", lambda value: deadline_budget(value, lambda: clock[0]))

    @budget.bounded
    def probe():
        assert budget.timeout(600) == expected
        clock[0] = expected
        budget.checkpoint()

    with pytest.raises(sa.ArchiveRefused, match="archive budget exhausted"):
        probe(budget_seconds=seconds)
    assert budget.timeout(600) == 600


def test_pass_remaining_allowance_uses_the_pass_clock():
    clock = [100.0]
    budget = bo.Budget(4, clock=lambda: clock[0])
    assert budget.archive_seconds() == 4
    clock[0] = 103.0
    assert budget.archive_seconds() == 1
    clock[0] = 105.0
    assert budget.archive_seconds() == 0
    assert bo.Budget().archive_seconds() is None


@pytest.mark.parametrize("phase", ["_write_payload", "verify_complete_archive", "_fsync_tree"])
def test_deadline_during_payload_work_keeps_source_and_removes_partial(board, monkeypatch, phase):
    from hermes_cli import kanban_scratch_archive_budget as budget
    from hermes_cli.git_budget import deadline_budget
    tid, path = base._task()
    clock = [0.0]
    monkeypatch.setattr(budget, "deadline_budget", lambda seconds: deadline_budget(seconds, lambda: clock[0]))
    original = getattr(sa, phase)

    def expire(*args, **kwargs):
        clock[0] = 61.0
        return original(*args, **kwargs)

    monkeypatch.setattr(sa, phase, expire)
    with pytest.raises(sa.ArchiveRefused, match="archive budget exhausted"):
        sa.archive_workspace(path, base._archive(tid), task_id=tid, completed_at=base.OLD, budget_seconds=60)
    assert (path / "notes.txt").read_text() == "scratch"
    assert not base._archive(tid).exists()
    assert not list(base._archive(tid).parent.glob(tid + ".partial-*"))


@pytest.mark.parametrize("rel, expected", [
    ("pytest-of-user/r", True), ("cache/pytest-1/r", True),
    ("pytest-current/r", False), ("pytest-x/r", False), ("my-pytest-1/r", False),
])
def test_pytest_component_matching_is_narrow(rel, expected):
    from hermes_cli import kanban_scratch_archive_budget as budget
    assert bool(budget.pytest_output(rel)) is expected


@pytest.mark.parametrize("payload", [b"\xff", b"a\rb", b"a\r\nb", b"a\nb\0c"])
def test_ownership_probe_preserves_bytes_exactly(payload):
    import sys
    from hermes_cli import kanban_scratch_archive_ownership as ownership
    code = f"import os; os.write(1, {payload!r}); os.write(2, {payload!r})"
    result = ownership._run([sys.executable, "-c", code], capture_output=True, timeout=10)
    assert result.returncode == 0 and result.stdout == payload and result.stderr == payload


def test_ownership_probe_timeout_raises_like_subprocess_run():
    import subprocess
    import sys
    from hermes_cli import kanban_scratch_archive_ownership as ownership
    with pytest.raises(subprocess.TimeoutExpired):
        ownership._run([sys.executable, "-c", "import threading; threading.Event().wait(60)"],
                       capture_output=True, timeout=0.1)


def test_sudo_true_timeout_stays_unadopted_but_spent_allowance_refuses(monkeypatch, tmp_path):
    import subprocess
    from hermes_cli import kanban_scratch_archive_budget as budget
    from hermes_cli import kanban_scratch_archive_ownership as ownership
    monkeypatch.setattr(ownership.os, "geteuid", lambda: 1000)
    monkeypatch.setattr(ownership.os, "getegid", lambda: 1000)
    monkeypatch.setattr(ownership.sys, "platform", "linux")

    def hang(argv, **kwargs):
        raise subprocess.TimeoutExpired(argv, kwargs["timeout"])

    monkeypatch.setattr(ownership, "_run", hang)
    assert ownership.adopt(tmp_path) == []  # the probe's own timeout: continue unadopted, as before

    clock = [0.0]
    from hermes_cli.git_budget import deadline_budget
    monkeypatch.setattr(budget, "deadline_budget", lambda value: deadline_budget(value, lambda: clock[0]))

    @budget.bounded
    def spent():
        def expire(argv, **kwargs):
            clock[0] = 5.0
            raise subprocess.TimeoutExpired(argv, kwargs["timeout"])
        monkeypatch.setattr(ownership, "_run", expire)
        return ownership.adopt(tmp_path)

    with pytest.raises(sa.ArchiveRefused, match="archive budget exhausted"):
        spent(budget_seconds=1)


def test_dangling_gitlink_archives_all_existing_bytes(board):
    tid, path = base._task()
    nested = path / "apply-check"
    nested.mkdir()
    pointer = "gitdir: /missing/worktrees/apply-check\n"
    (nested / ".git").write_text(pointer)
    (nested / "local.txt").write_text("unique work")
    assert base._gc() == 0
    assert not path.exists()
    with tarfile.open(base._archive(tid) / sa.PAYLOAD_DIR / "tree.tar.gz") as archive:
        assert archive.extractfile("apply-check/.git").read() == pointer.encode()
        assert archive.extractfile("apply-check/local.txt").read() == b"unique work"
