"""Retained quota artifacts must not gate the ordinary gateway startup funnel."""
import asyncio
from pathlib import Path

import pytest


@pytest.mark.parametrize("marker", ["promise", "intent", "both", "none"])
@pytest.mark.parametrize("helper_present", [False, True])
def test_startup_reaches_config_without_retired_quota_authority(
    tmp_path, monkeypatch, marker, helper_present,
):
    from gateway import run_bootstrap as bootstrap

    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / ".bb-hermes"))
    root = tmp_path / ".hermes"
    root.mkdir()
    artifacts = {}
    if marker in ("promise", "both"):
        artifacts[root / "github-quota-cp-required.json"] = b"retained invalid promise\n"
    if marker in ("intent", "both"):
        artifacts[root / "logs/github-quota/audit.sqlite.exclusive-intent.json"] = b"retained intent\n"
    if helper_present:
        artifacts[root / "bin/github_quota.py"] = b"raise SystemExit(75)\n"
    for path, content in artifacts.items():
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content)

    monkeypatch.setattr(bootstrap, "_refuse_profile_run_elsewhere", lambda: None)
    monkeypatch.setattr(bootstrap, "_start_gateway_resolve_terminal_cwd", lambda: None)
    monkeypatch.setattr("hermes_cli.update_proxy_env.restore_user_proxy_env", lambda: None)
    monkeypatch.setattr("hermes_cli.resource_limits.apply_nofile_soft_limit", lambda: None)
    monkeypatch.setattr("gateway.code_skew.record_boot_fingerprint", lambda: None)
    monkeypatch.setattr(bootstrap, "is_worker_isolated_home", lambda: True)
    resolved = []

    def no_config(config, *, isolated_worker):
        resolved.append((config, isolated_worker))
        return None, []

    monkeypatch.setattr(bootstrap, "_resolve_boot_config_and_profiles", no_config)
    assert asyncio.run(bootstrap._start_gateway_runtime(replace=True, force=True)) is False
    assert resolved == [(None, True)]
    assert {path: path.read_bytes() for path in artifacts} == artifacts
    assert sorted(path for path in root.rglob("*") if path.is_file()) == sorted(artifacts)
