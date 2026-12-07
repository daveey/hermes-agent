"""Harness-owned Git ignores executable fsmonitors and ambient Git controls."""

import os
import shlex
import subprocess

import pytest

from agent.checkpoints import manager


@pytest.mark.platforms("posix")
def test_checkpoint_never_executes_configured_fsmonitor(tmp_path):
    work = tmp_path / "project"
    work.mkdir()
    source = work / "café.txt"
    source.write_text("before\n", encoding="utf-8")
    marker = tmp_path / "fsmonitor-ran"
    hook = tmp_path / "fsmonitor"
    hook.write_text(f"#!/bin/sh\nprintf called >> {shlex.quote(str(marker))}\nexit 1\n")
    hook.chmod(0o755)
    env = {k: v for k, v in os.environ.items() if not k.upper().startswith("GIT_")}
    env.update(GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_SYSTEM=os.devnull)

    def git(*args, cwd=work):
        return subprocess.run(
            ["git", *args], cwd=cwd, env=env, check=True,
            capture_output=True, text=True,
        )

    git("init", "-q")
    git("config", "core.fsmonitor", str(hook))
    git("add", ".")
    # Positive control: the fixture really is executable by ordinary user Git.
    assert marker.exists()
    marker.unlink()

    checkpoints = manager.CheckpointManager(enabled=True)
    assert checkpoints.ensure_checkpoint(str(work))
    store = manager._store_path()
    # Also cover a pre-existing shadow store with hostile local configuration.
    git("--git-dir", str(store), "config", "core.fsmonitor", str(hook))
    source.write_text("after\n", encoding="utf-8")
    checkpoints.new_turn()
    assert checkpoints.ensure_checkpoint(str(work))
    entries = checkpoints.list_checkpoints(str(work))
    assert len(entries) == 2
    assert checkpoints.diff(str(work), entries[-1]["hash"])["success"]
    assert not marker.exists()
    ok, output, error = manager._run_git(
        ["ls-tree", "--name-only", "-r", entries[0]["hash"]], store, str(work),
    )
    assert ok, error
    assert "café.txt" in output
    assert not marker.exists()


def test_checkpoint_scrubs_ambient_git_controls(tmp_path, monkeypatch):
    work = tmp_path / "project"
    work.mkdir()
    (work / "data.txt").write_text("snapshot\n")
    hostile = {
        "GIT_CONFIG_COUNT": "1", "GIT_CONFIG_KEY_0": "core.bare",
        "GIT_CONFIG_VALUE_0": "true", "GIT_CONFIG_PARAMETERS": "'core.bare=true'",
        "GIT_COMMON_DIR": str(tmp_path / "wrong-common"),
        "GIT_OBJECT_DIRECTORY": str(tmp_path / "wrong-objects"),
        "GIT_DIR": str(tmp_path / "wrong-repo"),
        "GIT_WORK_TREE": str(tmp_path / "wrong-tree"),
        "GIT_INDEX_FILE": str(tmp_path / "wrong-index"),
        "GIT_NAMESPACE": "wrong", "GIT_TRACE": str(tmp_path / "trace"),
        "GIT_LITERAL_PATHSPECS": "1", "GIT_FUTURE_CONTROL": "unknown",
    }
    for key, value in hostile.items():
        monkeypatch.setenv(key, value)
    checkpoints = manager.CheckpointManager(enabled=True)
    assert checkpoints.ensure_checkpoint(str(work))
    assert checkpoints.list_checkpoints(str(work))
    env = manager._git_env(manager._store_path(), str(work))
    assert {key for key in env if key.upper().startswith("GIT_")} == {
        "GIT_DIR", "GIT_WORK_TREE", "GIT_CONFIG_GLOBAL",
        "GIT_CONFIG_SYSTEM", "GIT_CONFIG_NOSYSTEM",
    }
    assert not (tmp_path / "trace").exists()
    assert not (tmp_path / "wrong-index").exists()
    assert all(os.environ[key] == value for key, value in hostile.items())
