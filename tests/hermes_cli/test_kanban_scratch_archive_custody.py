"""Copy-only scratch archive API that worker custody (state scaler) imports on the Aurora-only core.

Regression for the #5059 realignment, which deleted ``kanban_scratch_archive``: the installed scaler
census/copy path failed with ``ImportError`` and fleet scale-in lost its complete-copy proof. The API is
copy-only: no SQLite/Board mutation authority, no detach, no delete, no chown for live custody.
"""
from __future__ import annotations

import ast
import os
import subprocess
import tarfile
from pathlib import Path

import pytest

from hermes_cli import kanban_scratch_archive as sa

GIT = ["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid"]


def _git(repo: Path, *args: str) -> None:
    subprocess.run([*GIT, *args], cwd=repo, check=True, capture_output=True)


def _tree(root: Path) -> Path:
    ws = root / "t_00000000"
    ws.mkdir()
    (ws / "plain.txt").write_text("live bytes\n")
    (ws / "empty").mkdir()
    (ws / "link").symlink_to("plain.txt")
    (ws / "dangling").symlink_to("/nonexistent/target")
    repo = ws / "repo"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    (repo / "tracked.txt").write_text("one\n")
    _git(repo, "add", "tracked.txt")
    _git(repo, "commit", "-q", "-m", "local only commit")
    (repo / "tracked.txt").write_text("two (dirty)\n")
    (repo / "untracked.txt").write_text("untracked\n")
    (repo / ".gitignore").write_text("ignored.bin\n")
    (repo / "ignored.bin").write_bytes(b"\x00ignored\xff")
    return ws


def test_custody_api_is_copy_only_and_sqlite_free():
    for name in ("archive_workspace", "check_snapshot", "verify_complete_archive", "ArchiveRefused", "PAYLOAD_DIR"):
        assert hasattr(sa, name), name
    # Retired mutation authority must not come back with the copy API.
    for name in ("remove_archived", "gc_archive", "prune"):
        assert not hasattr(sa, name), name
    imported = set()
    for mod in ("kanban_scratch_archive", "kanban_scratch_archive_fallback", "kanban_scratch_archive_omit",
                "kanban_scratch_archive_ownership", "kanban_scratch_archive_shapes", "kanban_scratch_archive_budget"):
        src = (Path(sa.__file__).parent / f"{mod}.py").read_text()
        for node in ast.walk(ast.parse(src)):
            if isinstance(node, ast.ImportFrom) and node.module:
                imported.add(node.module)
                imported.update(f"{node.module}.{a.name}" for a in node.names)
            elif isinstance(node, ast.Import):
                imported.update(a.name for a in node.names)
    assert not {i for i in imported if "kanban_db" in i or "kanban_sync" in i or "sqlite" in i}


def test_complete_copy_preserves_git_ignored_links_and_empty_dirs(tmp_path):
    ws = _tree(tmp_path)
    archive = sa.archive_workspace(ws, tmp_path / "out" / "t_00000000", task_id="t_00000000",
                                   completed_at=None, owner_check=lambda: False, adopt_foreign=False)
    manifest = sa.verify_complete_archive(archive)
    assert manifest
    payload = archive / sa.PAYLOAD_DIR
    with tarfile.open(payload / "tree.tar.gz") as tar:
        names = {m.name.lstrip("./"): m for m in tar.getmembers()}
    assert names["repo/ignored.bin"].isfile()
    assert names["repo/untracked.txt"].isfile()
    assert names["empty"].isdir()
    assert names["link"].issym() and names["link"].linkname == "plain.txt"
    assert names["dangling"].issym()
    assert any(n.startswith("repo/.git/") for n in names)
    # Git supplement for the unpushed commit and the dirty tracked change.
    repo_meta = list((archive).rglob("commits.bundle")) + list((archive).rglob("tracked.diff"))
    assert repo_meta
    # The source is untouched and still matches the recorded snapshot.
    sa.check_snapshot(ws, archive.snapshot)
    assert (ws / "repo" / "ignored.bin").read_bytes() == b"\x00ignored\xff"


def test_source_mutation_after_copy_is_detected(tmp_path):
    ws = _tree(tmp_path)
    archive = sa.archive_workspace(ws, tmp_path / "out" / "t_00000000", task_id="t_00000000",
                                   completed_at=None, adopt_foreign=False)
    (ws / "plain.txt").write_text("changed after the copy\n")
    with pytest.raises((sa.ArchiveRefused, ValueError)):
        sa.check_snapshot(ws, archive.snapshot)
    (ws / "new-live-file").write_text("x")
    with pytest.raises((sa.ArchiveRefused, ValueError)):
        sa.check_snapshot(ws, archive.snapshot)


def test_corrupt_archive_payload_is_refused(tmp_path):
    ws = _tree(tmp_path)
    archive = sa.archive_workspace(ws, tmp_path / "out" / "t_00000000", task_id="t_00000000",
                                   completed_at=None, adopt_foreign=False)
    tree = archive / sa.PAYLOAD_DIR / "tree.tar.gz"
    data = bytearray(tree.read_bytes())
    data[len(data) // 2] ^= 0xFF
    tree.write_bytes(bytes(data))
    with pytest.raises((sa.ArchiveRefused, OSError, EOFError, tarfile.TarError)):
        sa.verify_complete_archive(archive)
    assert ws.exists()


def test_reserved_payload_name_is_refused_and_source_kept(tmp_path):
    ws = _tree(tmp_path)
    (ws / sa.PAYLOAD_DIR).mkdir()
    with pytest.raises(sa.ArchiveRefused):
        sa.archive_workspace(ws, tmp_path / "out" / "t_00000000", task_id="t_00000000",
                             completed_at=None, adopt_foreign=False)
    assert (ws / "plain.txt").read_text() == "live bytes\n"
    assert not list((tmp_path / "out").glob("*")) if (tmp_path / "out").exists() else True


def test_git_symlink_is_refused(tmp_path):
    ws = _tree(tmp_path)
    (ws / "bad").mkdir()
    (ws / "bad" / ".git").symlink_to(ws / "repo" / ".git")
    with pytest.raises(sa.ArchiveRefused):
        sa.archive_workspace(ws, tmp_path / "out" / "t_00000000", task_id="t_00000000",
                             completed_at=None, adopt_foreign=False)


def test_live_custody_never_chowns_or_records_ownership(tmp_path, monkeypatch):
    from hermes_cli import kanban_scratch_archive_ownership as own

    def boom(*a, **k):
        raise AssertionError("live custody must not adopt (chown/chmod/record) foreign entries")

    monkeypatch.setattr(own, "adopt", boom)
    ws = _tree(tmp_path)
    archive = sa.archive_workspace(ws, tmp_path / "out" / "t_00000000", task_id="t_00000000",
                                   completed_at=None, owner_check=lambda: False, adopt_foreign=False)
    sa.verify_complete_archive(archive)
    assert not list(ws.rglob(own.RECORD_NAME))


def test_default_is_copy_only_and_never_adopts(tmp_path, monkeypatch):
    from hermes_cli import kanban_scratch_archive_ownership as own

    def boom(*a, **k):
        raise AssertionError("the default must not chown/chmod/record foreign entries")

    monkeypatch.setattr(own, "adopt", boom)
    ws = _tree(tmp_path)
    archive = sa.archive_workspace(ws, tmp_path / "out" / "t_00000000", task_id="t_00000000",
                                   completed_at=None, owner_check=lambda: True)
    sa.verify_complete_archive(archive)
    assert not list(ws.rglob(own.RECORD_NAME))


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="fifo needed")
def test_fifo_is_recorded_without_reading_content(tmp_path):
    ws = _tree(tmp_path)
    os.mkfifo(ws / "pipe")
    archive = sa.archive_workspace(ws, tmp_path / "out" / "t_00000000", task_id="t_00000000",
                                   completed_at=None, adopt_foreign=False)
    manifest = sa.verify_complete_archive(archive)
    assert "pipe" in str(manifest)


def test_repo_git_env_accepts_shared_budget(tmp_path):
    from hermes_cli import _subprocess_compat as compat

    repo = tmp_path / "r"
    repo.mkdir()
    _git(repo, "init", "-q")
    spent = []

    def budget(cap):
        spent.append(cap)
        return cap

    assert compat.noninteractive_repo_git_env(repo, budget=budget) is not None
    assert spent and all(c == 2 for c in spent)

    def exhausted(cap):
        raise TimeoutError("spent")

    with pytest.raises(TimeoutError):
        compat.noninteractive_repo_git_env(repo, budget=exhausted)


def test_git_inspection_never_rewrites_the_live_source_index(tmp_path):
    """Review finding: ``git diff`` refreshes .git/index when only stat data drifted; custody must not."""
    ws = _tree(tmp_path)
    repo = ws / "clean"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    (repo / "tracked.txt").write_text("same content\n")
    _git(repo, "add", "tracked.txt")
    _git(repo, "commit", "-q", "-m", "c")
    os.utime(repo / "tracked.txt", (1_000_000_000, 1_000_000_000))  # stat drift only; content unchanged
    index = repo / ".git" / "index"
    before = (index.read_bytes(), index.stat().st_mtime_ns)
    archive = sa.archive_workspace(ws, tmp_path / "out" / "t_00000000", task_id="t_00000000",
                                   completed_at=None, adopt_foreign=False)
    sa.verify_complete_archive(archive)
    assert (index.read_bytes(), index.stat().st_mtime_ns) == before
    sa.check_snapshot(ws, archive.snapshot)
