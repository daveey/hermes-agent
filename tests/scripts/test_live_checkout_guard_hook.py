"""Unit tests for scripts/live_checkout_guard_hook.py."""

from __future__ import annotations

import io
import os
import subprocess
import sys
from pathlib import Path

import pytest

from scripts import live_checkout_guard_hook as guard

REPO_ROOT = Path(__file__).resolve().parents[2]
HOOK_SCRIPT = REPO_ROOT / "scripts" / "live_checkout_guard_hook.py"


def _git(cwd: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", *args],
        cwd=str(cwd),
        stdin=subprocess.DEVNULL,
        capture_output=True,
        encoding="utf-8",
        timeout=15,
        check=True,
    )
    return proc.stdout.strip()


def _init_repo(path: Path) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    _git(path, "init", "-b", "main")
    _git(path, "config", "user.name", "Test User")
    _git(path, "config", "user.email", "test@example.com")
    (path / "README.md").write_text("hello\n", encoding="utf-8")
    _git(path, "add", "README.md")
    _git(path, "commit", "-m", "initial")
    return path


def _clean_env(base_home: Path, **extra: str) -> dict[str, str]:
    env = {
        "PATH": os.environ.get("PATH", ""),
        "HOME": str(base_home),
    }
    for var in guard.AGENT_ENV_VARS:
        env.pop(var, None)
    env.update(extra)
    return env


def test_refuses_direct_commit_in_hermes_home_live_checkout(tmp_path):
    hermes_home = tmp_path / ".hermes"
    live_repo = _init_repo(hermes_home / "hermes-agent")
    env = _clean_env(tmp_path, HERMES_HOME=str(hermes_home))

    buf = io.StringIO()
    rc = guard.check_live_checkout(cwd=str(live_repo), env=env, stderr=buf)
    assert rc == 1
    msg = buf.getvalue()
    assert "hermes-core-wt new <slug>" in msg
    assert "git worktree add --detach" in msg


def test_refuses_direct_commit_in_default_home_live_checkout(tmp_path):
    live_repo = _init_repo(tmp_path / ".hermes" / "hermes-agent")
    env = _clean_env(tmp_path)

    buf = io.StringIO()
    rc = guard.check_live_checkout(cwd=str(live_repo), env=env, stderr=buf)
    assert rc == 1
    assert "refusing direct commit in live checkout" in buf.getvalue()


def test_refuses_direct_commit_in_live_core_checkout_override_and_subdir(tmp_path):
    live_repo = _init_repo(tmp_path / "custom-live")
    subdir = live_repo / "nested"
    subdir.mkdir()
    env = _clean_env(tmp_path, LIVE_CORE_CHECKOUT=str(live_repo))

    buf = io.StringIO()
    rc = guard.check_live_checkout(cwd=str(subdir), env=env, stderr=buf)
    assert rc == 1
    assert "refusing direct commit in live checkout" in buf.getvalue()


def test_allows_linked_detached_worktree_off_live_checkout(tmp_path):
    hermes_home = tmp_path / ".hermes"
    live_repo = _init_repo(hermes_home / "hermes-agent")
    wt_dir = tmp_path / "_wt" / "feature-fix"
    _git(live_repo, "worktree", "add", "--detach", str(wt_dir), "HEAD")

    env = _clean_env(
        tmp_path,
        HERMES_HOME=str(hermes_home),
        LIVE_CORE_CHECKOUT=str(live_repo),
        HERMES_AGENT="1",
    )
    buf = io.StringIO()
    rc = guard.check_live_checkout(cwd=str(wt_dir), env=env, stderr=buf)
    assert rc == 0
    assert buf.getvalue() == ""


def test_allows_non_live_clone_such_as_ci_or_temp_checkout(tmp_path):
    other_clone = _init_repo(tmp_path / "ci-runner-checkout")
    env = _clean_env(tmp_path, HERMES_HOME=str(tmp_path / ".hermes"), HERMES_AGENT="1")

    buf = io.StringIO()
    rc = guard.check_live_checkout(cwd=str(other_clone), env=env, stderr=buf)
    assert rc == 0
    assert buf.getvalue() == ""


def test_human_break_glass_allows_live_commit_without_agent_env(tmp_path):
    hermes_home = tmp_path / ".hermes"
    live_repo = _init_repo(hermes_home / "hermes-agent")
    env = _clean_env(tmp_path, HERMES_HOME=str(hermes_home), HERMES_LIVE_COMMIT_OK="1")

    buf = io.StringIO()
    rc = guard.check_live_checkout(cwd=str(live_repo), env=env, stderr=buf)
    assert rc == 0
    assert "HERMES_LIVE_COMMIT_OK=1" in buf.getvalue()


@pytest.mark.parametrize("agent_var", guard.AGENT_ENV_VARS)
def test_human_break_glass_is_refused_when_any_agent_env_is_set(tmp_path, agent_var):
    hermes_home = tmp_path / ".hermes"
    live_repo = _init_repo(hermes_home / "hermes-agent")
    env = _clean_env(
        tmp_path,
        HERMES_HOME=str(hermes_home),
        HERMES_LIVE_COMMIT_OK="1",
        **{agent_var: "active"},
    )

    buf = io.StringIO()
    rc = guard.check_live_checkout(cwd=str(live_repo), env=env, stderr=buf)
    assert rc == 1
    msg = buf.getvalue()
    assert "break-glass is disabled in agent sessions" in msg
    assert agent_var in msg


def test_refuses_fail_closed_outside_git_repo(tmp_path):
    env = _clean_env(tmp_path)
    buf = io.StringIO()
    rc = guard.check_live_checkout(cwd=str(tmp_path), env=env, stderr=buf)
    assert rc == 1
    assert "fail-closed" in buf.getvalue()


def test_cli_entrypoint_blocks_live_checkout_via_subprocess(tmp_path):
    hermes_home = tmp_path / ".hermes"
    live_repo = _init_repo(hermes_home / "hermes-agent")
    env = _clean_env(tmp_path, HERMES_HOME=str(hermes_home))

    proc = subprocess.run(
        [sys.executable, str(HOOK_SCRIPT)],
        cwd=str(live_repo),
        env=env,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        encoding="utf-8",
        timeout=15,
        check=False,
    )
    assert proc.returncode == 1
    assert "hermes-core-wt new <slug>" in proc.stderr


def test_lefthook_wires_live_checkout_guard():
    text = (REPO_ROOT / "lefthook.yml").read_text(encoding="utf-8-sig")
    assert "scripts/live_checkout_guard_hook.py" in text
