"""Real local Git proofs for opt-in retry checkpoints and published-history refusal."""

import subprocess
from types import SimpleNamespace

import pytest

from hermes_cli import kanban_db_workspace as workspace


def git(path, *args):
    return subprocess.run(
        ["git", "-C", str(path), "-c", "user.name=Fixture", "-c", "user.email=fixture@example.com", *args],
        capture_output=True, text=True, check=True,
    ).stdout.strip()


@pytest.fixture
def checkout(tmp_path):
    remote, main, tree = tmp_path / "remote.git", tmp_path / "main", tmp_path / "task"
    remote.mkdir()
    main.mkdir()
    git(remote, "init", "--bare")
    git(main, "init")
    (main / "file").write_text("start")
    git(main, "add", "file")
    git(main, "commit", "-m", "start")
    git(main, "remote", "add", "origin", str(remote))
    git(main, "worktree", "add", "-b", "wt/task", str(tree))
    yield tree
    git(main, "worktree", "remove", "--force", str(tree))


def commit(tree):
    (tree / "file").write_text("changed")
    git(tree, "add", "file")
    git(tree, "commit", "-m", "run work")
    return git(tree, "rev-parse", "HEAD")


def test_opt_in_reset_retains_backup_and_untracked_files(checkout):
    start = git(checkout, "rev-parse", "HEAD")
    workspace.record_workspace_run_start(checkout, "task", "run1")
    head = commit(checkout)
    (checkout / "untracked").write_text("keep")
    with pytest.raises(ValueError, match="opt-in"):
        workspace.reset_workspace_to_run_start(checkout, "task", "run1")
    assert git(checkout, "rev-parse", "HEAD") == head
    workspace.reset_workspace_to_run_start(checkout, "task", "run1", opt_in=True)
    assert git(checkout, "rev-parse", "HEAD") == start
    assert (checkout / "file").read_text() == "start"
    assert (checkout / "untracked").read_text() == "keep"
    assert git(checkout, "rev-parse", f"refs/hermes/retry-backup/{head}") == head


def test_pushed_commit_refuses_reset_even_when_tracking_ref_was_missing(checkout):
    workspace.record_workspace_run_start(checkout, "task", "run1")
    head = commit(checkout)
    git(checkout, "push", "origin", "HEAD:refs/heads/published")
    git(checkout, "update-ref", "-d", "refs/remotes/origin/published")
    with pytest.raises(ValueError, match="pushed"):
        workspace.reset_workspace_to_run_start(checkout, "task", "run1", opt_in=True)
    assert git(checkout, "rev-parse", "HEAD") == head
    assert (checkout / "file").read_text() == "changed"


def test_checkpoint_is_immutable_and_dirty_work_refuses_reset(checkout):
    workspace.record_workspace_run_start(checkout, "task", "run1")
    start = git(checkout, "rev-parse", workspace._run_start_ref("task", "run1"))
    head = commit(checkout)
    workspace.record_workspace_run_start(checkout, "task", "run1")
    assert git(checkout, "rev-parse", workspace._run_start_ref("task", "run1")) == start
    (checkout / "file").write_text("uncommitted")
    with pytest.raises(RuntimeError, match="reset failed"):
        workspace.reset_workspace_to_run_start(checkout, "task", "run1", opt_in=True)
    assert git(checkout, "rev-parse", "HEAD") == head
    assert (checkout / "file").read_text() == "uncommitted"


def test_default_resolution_keeps_work_and_records_each_run(checkout):
    task = SimpleNamespace(id="task", workspace_kind="worktree", workspace_path=str(checkout),
                           branch_name="wt/task", current_run_id="run1")
    workspace.resolve_workspace(task)
    head = commit(checkout)
    task.current_run_id = "run2"
    assert workspace.resolve_workspace(task) == checkout
    assert git(checkout, "rev-parse", "HEAD") == head
    assert git(checkout, "rev-parse", workspace._run_start_ref("task", "run2")) == head
    workspace.resolve_workspace(task, reset_to_run_start="run1")
    assert (checkout / "file").read_text() == "start"


def test_dirty_start_has_no_checkpoint(checkout):
    (checkout / "file").write_text("preexisting")
    workspace.record_workspace_run_start(checkout, "task", "run1")
    with pytest.raises(RuntimeError, match="rev-parse failed"):
        workspace.reset_workspace_to_run_start(checkout, "task", "run1", opt_in=True)
    assert (checkout / "file").read_text() == "preexisting"


@pytest.mark.parametrize("published_ref", ["refs/heads/published", "refs/tags/published"])
def test_pushed_commit_outside_configured_fetch_refspec_refuses_reset(checkout, published_ref):
    workspace.record_workspace_run_start(checkout, "task", "run1")
    start = git(checkout, "rev-parse", "HEAD")
    git(checkout, "push", "origin", f"{start}:refs/heads/main")
    head = commit(checkout)
    git(checkout, "push", "origin", f"HEAD:{published_ref}")
    git(checkout, "config", "remote.origin.fetch", "+refs/heads/main:refs/remotes/origin/main")
    git(checkout, "config", "remote.origin.skipFetchAll", "true")
    git(checkout, "update-ref", "-d", "refs/remotes/origin/published")
    with pytest.raises(ValueError, match="pushed"):
        workspace.reset_workspace_to_run_start(checkout, "task", "run1", opt_in=True)
    assert git(checkout, "rev-parse", "HEAD") == head


def test_reset_refuses_actual_foreign_branch_in_reused_canonical_path(checkout):
    main = checkout.parent / "main"
    target = main / ".worktrees" / "task"
    target.parent.mkdir()
    git(main, "worktree", "move", str(checkout), str(target))
    try:
        workspace.record_workspace_run_start(target, "task", "run1")
        git(target, "switch", "-c", "other-task")
        head = commit(target)
        task = SimpleNamespace(id="task", workspace_kind="worktree", workspace_path=str(main),
                               branch_name="wt/task", current_run_id="run2")
        with pytest.raises(ValueError, match="another task"):
            workspace.resolve_workspace(task, reset_to_run_start="run1")
        assert git(target, "rev-parse", "HEAD") == head
    finally:
        git(main, "worktree", "move", str(target), str(checkout))


def test_failed_remote_verification_never_resets(checkout):
    workspace.record_workspace_run_start(checkout, "task", "run1")
    head = commit(checkout)
    git(checkout, "remote", "set-url", "origin", str(checkout / "absent.git"))
    with pytest.raises(RuntimeError, match="fetch failed"):
        workspace.reset_workspace_to_run_start(checkout, "task", "run1", opt_in=True)
    assert git(checkout, "rev-parse", "HEAD") == head
