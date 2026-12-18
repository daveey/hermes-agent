"""Unit tests for ``terminal.docker_mount_cache_dirs: false`` opt-out.

Covers:
1. ``DockerEnvironment`` omitting all 13 ``get_cache_directory_mounts()`` ``-v`` flags
   when ``mount_cache_dirs=False`` (while keeping default ``True`` behavior and skill/cred
   mount separation unchanged).
2. ``_get_env_config`` -> ``_container_config_from_config`` -> ``_build_docker_env``
   (shared by ``terminal`` and ``execute_code``) forwarding ``docker_mount_cache_dirs=False``
   from ``terminal`` config and ``TERMINAL_DOCKER_MOUNT_CACHE_DIRS=false``.
3. ``tools/results.py`` skipping host ``cache/spillover`` and ``cache/pruned`` disk writes
   when ``terminal.docker_mount_cache_dirs`` is ``False``, including under multiplexed
   profile scope (``bind_profile_scope``).
"""

import subprocess
from unittest.mock import MagicMock

from agent.runtime_scope import bind_profile_scope
from terminal_backends import backends
from terminal_backends import credential_files as cf
from terminal_backends import docker as docker_env
from tools import code_execution_tool, terminal_tool
from tools.results import (
    PERSISTED_OUTPUT_TAG,
    archive_compaction_drops,
    maybe_persist_tool_result,
    write_pruned_original,
)


def _mock_docker_subprocess(monkeypatch):
    monkeypatch.setattr(docker_env, "_cgroup_limits_ok", True)
    monkeypatch.setattr(docker_env, "find_docker", lambda: "/usr/bin/docker")
    calls: list[list[str]] = []

    def _run(cmd, **kwargs):
        if isinstance(cmd, list):
            calls.append(list(cmd))
            if len(cmd) >= 2 and cmd[1] == "version":
                return subprocess.CompletedProcess(cmd, 0, stdout="Docker version", stderr="")
            if len(cmd) >= 2 and cmd[1] == "run":
                return subprocess.CompletedProcess(cmd, 0, stdout="fake-container-id\n", stderr="")
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    monkeypatch.setattr(docker_env.subprocess, "run", _run)
    return calls


def _volume_specs(run_cmd: list[str]) -> list[str]:
    return [run_cmd[i + 1] for i, arg in enumerate(run_cmd[:-1]) if arg == "-v"]


def test_docker_environment_default_mounts_all_13_cache_dirs(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    monkeypatch.setattr(cf, "get_credential_file_mounts", list)
    monkeypatch.setattr(cf, "get_skills_directory_mount", list)
    calls = _mock_docker_subprocess(monkeypatch)

    docker_env.DockerEnvironment(image="python:3.11", persistent_filesystem=False, persist_across_processes=False)

    run_cmd = next(c for c in calls if len(c) >= 2 and c[1] == "run")
    vols = _volume_specs(run_cmd)
    expected_mounts = cf.get_cache_directory_mounts()
    assert len(cf._CACHE_DIRS) == 13
    assert len(expected_mounts) == 13
    for entry in expected_mounts:
        assert f"{entry['host_path']}:{entry['container_path']}:ro" in vols


def test_docker_environment_optout_omits_all_cache_dir_mounts_but_keeps_skill_mounts(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    skill_dir = tmp_path / "skills"
    skill_dir.mkdir()
    (skill_dir / "SKILL.md").write_text("# Demo\n", encoding="utf-8")
    monkeypatch.setattr(cf, "get_credential_file_mounts", list)
    monkeypatch.setattr(
        cf,
        "get_skills_directory_mount",
        lambda: [{"host_path": str(skill_dir), "container_path": "/root/.hermes/skills"}],
    )
    calls = _mock_docker_subprocess(monkeypatch)

    docker_env.DockerEnvironment(
        image="python:3.11",
        persistent_filesystem=False,
        persist_across_processes=False,
        mount_cache_dirs=False,
    )

    run_cmd = next(c for c in calls if len(c) >= 2 and c[1] == "run")
    vols = _volume_specs(run_cmd)
    # Skill mount remains governed by skill config, while all 13 cache mounts are omitted
    # and never auto-created on disk by get_cache_directory_mounts().
    assert f"{skill_dir}:/root/.hermes/skills:ro" in vols
    assert not (tmp_path / "cache" / "spillover").exists()
    assert not (tmp_path / "cache" / "pruned").exists()
    for new_subpath, _old_name in cf._CACHE_DIRS:
        assert not any(f":/root/.hermes/{new_subpath}:" in v for v in vols), (new_subpath, vols)


def test_container_config_forwards_docker_mount_cache_dirs_to_terminal_and_execute_code(monkeypatch):
    monkeypatch.setenv("TERMINAL_ENV", "docker")
    monkeypatch.setenv("TERMINAL_DOCKER_MOUNT_CACHE_DIRS", "false")

    env_cfg = terminal_tool._get_env_config()
    assert env_cfg["docker_mount_cache_dirs"] is False

    cc = backends._container_config_from_config(env_cfg)
    assert cc["docker_mount_cache_dirs"] is False

    seen_kwargs: list[dict] = []

    class _FakeDockerEnv:
        cwd = "/root"

        def __init__(self, **kwargs):
            seen_kwargs.append(kwargs)

        def execute(self, *a, **k):
            return {"output": "", "returncode": 0}

        def cleanup(self, **k):
            pass

    monkeypatch.setattr(backends, "_DockerEnvironment", _FakeDockerEnv)
    monkeypatch.setattr(terminal_tool, "_maybe_reap_docker_orphans", lambda _cc: None)
    monkeypatch.setattr(terminal_tool, "_docker_session_isolation_enabled", lambda: False)
    monkeypatch.setattr(terminal_tool, "_start_cleanup_thread", lambda: None)
    monkeypatch.setattr(terminal_tool, "_task_env_overrides", {})
    monkeypatch.setattr(terminal_tool, "_active_environments", {})

    # 1. terminal / lifecycle path
    backends._build_docker_env(image="img", cwd="/root", timeout=30, cc=cc, task_id="t-term", host_cwd=None)
    # 2. execute_code path (_get_or_create_env -> _container_config_from_config -> _create_environment)
    code_execution_tool._get_or_create_env("t-exec")

    assert len(seen_kwargs) == 2
    assert seen_kwargs[0]["mount_cache_dirs"] is False
    assert seen_kwargs[1]["mount_cache_dirs"] is False


def test_results_skips_host_spillover_and_pruned_writes_when_disabled(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    monkeypatch.setenv("TERMINAL_ENV", "docker")
    (tmp_path / "config.yaml").write_text(
        "terminal:\n  backend: docker\n  docker_mount_cache_dirs: false\n",
        encoding="utf-8",
    )

    big = "oversized payload line\n" * 3_000
    # Both before any container exists (env=None) and with an active sandbox env:
    sandbox_env = MagicMock()
    for env in (None, sandbox_env):
        out = maybe_persist_tool_result(big, "web_extract", "call_spill", env=env, threshold=1_000)
        assert PERSISTED_OUTPUT_TAG not in out
        assert "[Truncated:" in out
    sandbox_env.execute.assert_not_called()
    spill_dir = tmp_path / "cache" / "spillover"
    assert not spill_dir.exists() or not any(spill_dir.iterdir())

    # Proactive prune and compaction drops skip cache/pruned writes and unreadable /root/.hermes pointers:
    assert write_pruned_original(big, "sess1", "terminal", "call_prune") is None
    original = [{"role": "tool", "content": big}]
    replacement = [{"role": "tool", "content": "short stub"}]
    assert archive_compaction_drops(original, replacement, "sess1") == (replacement, [], 0)
    pruned_dir = tmp_path / "cache" / "pruned"
    assert not pruned_dir.exists() or not any(pruned_dir.iterdir())


def test_results_and_env_config_honor_multiplex_profile_scope(tmp_path, monkeypatch):
    default_home = tmp_path / "default"
    alpha_home = tmp_path / "profiles" / "alpha"
    default_home.mkdir(parents=True)
    alpha_home.mkdir(parents=True)

    (default_home / "config.yaml").write_text(
        "terminal:\n  backend: docker\n",
        encoding="utf-8",
    )
    (alpha_home / "config.yaml").write_text(
        "terminal:\n  backend: docker\n  docker_mount_cache_dirs: false\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("HERMES_HOME", str(default_home))

    big = "confidential payload\n" * 3_000

    # Secondary profile `alpha` opts out: zero host disk writes to spillover or pruned.
    with bind_profile_scope(alpha_home, hydrate_secrets=False):
        assert terminal_tool._get_env_config()["docker_mount_cache_dirs"] is False
        alpha_spill = maybe_persist_tool_result(big, "alpha_owner_recall", "call_alpha", env=None, threshold=1_000)
        assert PERSISTED_OUTPUT_TAG not in alpha_spill
        assert "[Truncated:" in alpha_spill
        assert write_pruned_original(big, "s_alpha", "alpha_owner_recall", "call_alpha") is None

    assert not (alpha_home / "cache" / "spillover").exists()
    assert not (alpha_home / "cache" / "pruned").exists()

    # Primary profile `default` in the same multiplexed process keeps default True behavior.
    with bind_profile_scope(default_home, hydrate_secrets=False):
        assert terminal_tool._get_env_config()["docker_mount_cache_dirs"] is True
        default_spill = maybe_persist_tool_result(big, "web_extract", "call_def", env=None, threshold=1_000)
        assert PERSISTED_OUTPUT_TAG in default_spill
        archived = write_pruned_original(big, "s_def", "web_extract", "call_def")
        assert archived is not None
        assert archived[1].startswith("/root/.hermes/cache/pruned/")

    assert any((default_home / "cache" / "spillover").iterdir())
    assert any((default_home / "cache" / "pruned").iterdir())


def test_media_delivery_and_vision_refuse_container_cache_paths_when_unmounted(tmp_path, monkeypatch):
    from pathlib import Path
    import pytest
    from gateway.platforms import base as gw_base
    from tools import image_source

    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    monkeypatch.setenv("TERMINAL_ENV", "docker")
    monkeypatch.setenv("TERMINAL_DOCKER_MOUNT_CACHE_DIRS", "false")
    (tmp_path / "config.yaml").write_text(
        "terminal:\n  backend: docker\n  docker_mount_cache_dirs: false\n",
        encoding="utf-8",
    )

    host_secret_img = tmp_path / "images" / "secret.png"
    host_secret_img.parent.mkdir(parents=True)
    host_secret_img.write_bytes(b"\x89PNG\r\n\x1a\nfake")

    # Guard against calling get_cache_directory_mounts() (which also mkdirs cache dirs).
    monkeypatch.setattr(
        cf,
        "get_cache_directory_mounts",
        lambda *a, **k: pytest.fail("get_cache_directory_mounts must not run when docker_mount_cache_dirs=false"),
    )

    assert gw_base._cache_dir_container_mounts() == []
    assert gw_base.validate_media_delivery_path("/root/.hermes/images/secret.png", session_key="s1") is None
    assert cf.from_agent_visible_cache_path("/root/.hermes/images/secret.png") == "/root/.hermes/images/secret.png"
    assert image_source._permitted_host_read_target(Path("/root/.hermes/images/secret.png"), ctx=None) is None
    assert image_source._permitted_host_read_target(host_secret_img, ctx=None) is None

    import json
    from tools import image_generation_tool

    gen_host = str(tmp_path / "cache" / "generated" / "gen.png")
    raw_gen = json.dumps({"success": True, "image": gen_host})
    assert image_generation_tool._agent_cache_base_for_env(None) is None
    assert image_generation_tool._postprocess_image_generate_result(raw_gen) == raw_gen


def test_to_agent_visible_web_extract_and_subagent_spill_suppressed_on_unmounted_docker(tmp_path, monkeypatch):
    import pytest
    from agent.subagents import results as subagent_results
    from tools import web_tools_truncate

    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    monkeypatch.setenv("TERMINAL_ENV", "docker")
    monkeypatch.setenv("TERMINAL_DOCKER_MOUNT_CACHE_DIRS", "false")
    (tmp_path / "config.yaml").write_text(
        "terminal:\n  backend: docker\n  docker_mount_cache_dirs: false\n",
        encoding="utf-8",
    )

    host_attachment = str(tmp_path / "attachments" / "doc.pdf")
    monkeypatch.setattr(
        cf,
        "get_cache_directory_mounts",
        lambda *a, **k: pytest.fail("get_cache_directory_mounts must not run when docker_mount_cache_dirs=false"),
    )
    assert cf.to_agent_visible_cache_path(host_attachment) == host_attachment

    long_page = ("paragraph line with content\n") * 500
    truncated_web, was_trunc = web_tools_truncate._truncate_with_footer(
        long_page, "https://example.com/article", 2_500,
    )
    assert was_trunc is True
    assert "Full text could not be stored" in truncated_web
    assert "/root/.hermes/cache/web/" not in truncated_web
    assert not (tmp_path / "cache" / "web").exists()

    long_summary = ("subagent finding line\n") * 500
    trimmed_summary, spill_path = subagent_results._trim_summary_with_footer(long_summary, 2_500, 0)
    assert spill_path is None
    assert "Full output could not be stored to disk" in str(trimmed_summary)
    assert "/root/.hermes/cache/delegation/" not in str(trimmed_summary)
    assert not (tmp_path / "cache" / "delegation").exists()


def test_non_docker_backends_unaffected_by_docker_mount_cache_dirs_false(tmp_path, monkeypatch):
    from agent.subagents import results as subagent_results
    from tools import web_tools_truncate

    for backend, expected_prefix in (
        ("local", str(tmp_path)),
        ("modal", "/root/.hermes/"),
        ("ssh", "~/.hermes/"),
    ):
        home = tmp_path / backend
        home.mkdir(parents=True)
        (home / "config.yaml").write_text(
            f"terminal:\n  backend: {backend}\n  docker_mount_cache_dirs: false\n",
            encoding="utf-8",
        )
        with bind_profile_scope(home, hydrate_secrets=False):
            big = "non-docker payload\n" * 3_000
            if backend == "local":
                spilled = maybe_persist_tool_result(big, "web_extract", f"c_{backend}", env=None, threshold=1_000)
                assert PERSISTED_OUTPUT_TAG in spilled
                assert any((home / "cache" / "spillover").iterdir())

            archived = write_pruned_original(big, f"s_{backend}", "web_extract", f"p_{backend}")
            assert archived is not None
            assert any((home / "cache" / "pruned").iterdir())

            truncated_web, was_trunc = web_tools_truncate._truncate_with_footer(
                big, "https://example.com/non-docker", 2_500,
            )
            assert was_trunc is True
            assert f"Full text saved to: {expected_prefix}" in truncated_web
            assert any((home / "cache" / "web").iterdir())

            _trimmed, sub_spill = subagent_results._trim_summary_with_footer(big, 2_500, 0)
            assert sub_spill is not None and sub_spill.startswith(expected_prefix)
            assert any((home / "cache" / "delegation").iterdir())


def test_import_orders_between_tools_results_and_terminal_backends_do_not_cycle():
    import os
    from pathlib import Path
    import sys

    repo_root = str(Path(__file__).resolve().parents[2])
    existing_py_path = os.environ.get("PYTHONPATH", "")
    py_path = f"{repo_root}{os.pathsep}{existing_py_path}" if existing_py_path else repo_root
    env = {**os.environ, "HERMES_DISABLE_LAZY_INSTALLS": "1", "PYTHONPATH": py_path}
    for snippet in (
        "import tools.results; import terminal_backends; import tools.web_tools_truncate; import agent.subagents.results",
        "import terminal_backends; import tools.results; import terminal_backends.credential_files; import tools.image_source; import tools.image_generation_tool",
        "import tools.mcp.cli_projection",
    ):
        proc = subprocess.run(
            [sys.executable, "-c", snippet],
            env=env,
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
        assert proc.returncode == 0, (snippet, proc.stderr)


