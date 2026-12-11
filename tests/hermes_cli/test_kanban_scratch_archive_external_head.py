"""External worktree history must not be lost behind a complete-copy notice."""
from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

import pytest

from hermes_cli import kanban_scratch_archive as sa
from hermes_cli import kanban_scratch_archive_ownership as ownership


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid", *args],
        cwd=repo, check=True, capture_output=True, text=True,
    ).stdout.strip()


def _snapshot(root: Path) -> dict:
    # Ignore access time: reads are allowed, content/ownership/index writes are not.
    return {str(p.relative_to(root)): (p.read_bytes(), p.stat().st_mode,
            p.stat().st_uid, p.stat().st_gid, p.stat().st_mtime_ns, p.stat().st_ctime_ns)
            for p in root.rglob("*") if p.is_file()}


def _linked(tmp_path: Path, *, detached: bool, remote: bool) -> tuple[Path, Path, Path]:
    outside = tmp_path / "outside"
    outside.mkdir()
    _git(outside, "init", "-q", "-b", "main")
    # A detached maintenance child can remove maintenance.lock during _snapshot.
    # Keep the fixture quiescent without ignoring any source-tree mutations.
    _git(outside, "config", "maintenance.auto", "false")
    _git(outside, "config", "gc.auto", "0")
    (outside / "tracked").write_text("remote base\n")
    _git(outside, "add", "tracked")
    _git(outside, "commit", "-qm", "base")
    if remote:
        origin = tmp_path / "remote.git"
        _git(tmp_path, "init", "-q", "--bare", str(origin))
        _git(outside, "remote", "add", "origin", str(origin))
        _git(outside, "push", "-q", "origin", "main")
    ws = tmp_path / "workspace"
    ws.mkdir()
    linked = ws / "linked"
    flags = ["--detach"] if detached else ["-b", "local"]
    _git(outside, "worktree", "add", "-q", *flags, str(linked), "HEAD")
    return outside, ws, linked


@pytest.mark.parametrize("detached", [False, True], ids=["branch", "detached"])
@pytest.mark.parametrize("remote", [False, True], ids=["no-remote", "remote-base"])
def test_local_only_external_head_refuses_without_mutation(tmp_path, monkeypatch, detached, remote):
    outside, ws, linked = _linked(tmp_path, detached=detached, remote=remote)
    (linked / "tracked").write_text("local commit\n")
    _git(linked, "commit", "-qam", "local only")
    # Also exercise the dirty-index path without permitting it to refresh the source.
    os.utime(linked / "tracked", (1_000_000_000, 1_000_000_000))
    (linked / "untracked").write_text("live evidence\n")
    before = _snapshot(outside), _snapshot(ws)

    def forbidden(*args, **kwargs):
        raise AssertionError("copy-only archive must never adopt foreign files")

    monkeypatch.setattr(ownership, "adopt", forbidden)
    archive = tmp_path / "archive"
    with pytest.raises(sa.ArchiveRefused, match="external_gitdir.*unpushed HEAD"):
        sa.archive_workspace(ws, archive, task_id="t_00000000", completed_at=None,
                             adopt_foreign=False)
    assert not archive.exists()
    assert not list(tmp_path.glob("archive.partial-*"))
    assert (_snapshot(outside), _snapshot(ws)) == before
    assert _git(linked, "log", "-1", "--format=%s") == "local only"


@pytest.mark.parametrize("detached", [False, True], ids=["branch", "detached"])
def test_remote_reachable_external_head_still_copies_read_only(tmp_path, detached):
    outside, ws, linked = _linked(tmp_path, detached=detached, remote=True)
    os.utime(linked / "tracked", (1_000_000_000, 1_000_000_000))
    before = _snapshot(outside), _snapshot(ws)
    archive = sa.archive_workspace(ws, tmp_path / "archive", task_id="t_00000000",
                                   completed_at=None, adopt_foreign=False)
    sa.verify_complete_archive(archive)
    sa.check_snapshot(ws, archive.snapshot)
    meta = json.loads((archive / "linked" / "meta.json").read_text())
    assert meta["head"] == _git(linked, "rev-parse", "HEAD")
    assert meta["unpushed_refs"] == []
    assert (_snapshot(outside), _snapshot(ws)) == before
