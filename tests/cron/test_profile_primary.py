"""Profile cron configuration inherits only the canonical root CP file."""
from __future__ import annotations

from persistence.core.errors import StoreUnavailable, PermanentStoreError

import json
import os
import sqlite3

import pytest

from cron.storage.config import live_primary_config, primary_config


@pytest.fixture
def homes(tmp_path, monkeypatch):
    root = tmp_path / "root"
    profile = root / "profiles" / "alpha"
    profile.mkdir(parents=True)
    monkeypatch.setattr("hermes_constants.get_default_hermes_root", lambda: root)
    for key in ("HERMES_AURORA_PRIMARY", "HERMES_AURORA_CRON", "HERMES_AURORA_CP_URL",
                "HERMES_CONTROL_PLANE_URL", "HERMES_AURORA_CP_TOKEN",
                "HERMES_CP_API_TOKEN", "HERMES_CONTROL_PLANE_TOKEN"):
        monkeypatch.delenv(key, raising=False)
    (root / "aurora-cp.env").write_text(
        "HERMES_AURORA_PRIMARY=1\nHERMES_AURORA_CP_URL=http://127.0.0.1:1\n"
        "HERMES_AURORA_CP_TOKEN=root-token\n")
    return root, profile


def test_profile_inherits_root_without_mutating_environment(homes):
    root, profile = homes
    before = dict(os.environ)
    config = primary_config(profile)
    assert config is not None
    assert config.url == "http://127.0.0.1:1"
    assert config.token == "root-token"
    assert config.scope != primary_config(root).scope
    assert dict(os.environ) == before
    (profile / "cron-aurora-primary.json").write_text(
        json.dumps({"version": 1, "scope": config.scope}))
    assert live_primary_config(profile) == config


@pytest.mark.parametrize("source", ["aurora-cp.env", ".env", "process"])
@pytest.mark.parametrize("token_key", ["HERMES_AURORA_CP_TOKEN", "HERMES_CP_API_TOKEN",
                                       "HERMES_CONTROL_PLANE_TOKEN"])
def test_profile_override_precedence(homes, monkeypatch, source, token_key):
    _, profile = homes
    (profile / "aurora-cp.env").write_text(
        "HERMES_AURORA_CP_URL=http://127.0.0.1:2\nHERMES_AURORA_CP_TOKEN=profile-token\n")
    if source != "aurora-cp.env":
        (profile / ".env").write_text(
            f"HERMES_AURORA_CP_URL=http://127.0.0.1:3\n{token_key}=home-token\n")
    else:
        (profile / "aurora-cp.env").write_text(
            f"HERMES_AURORA_CP_URL=http://127.0.0.1:2\n{token_key}=profile-token\n")
    if source == "process":
        monkeypatch.setenv("HERMES_AURORA_CP_URL", "http://127.0.0.1:4")
        monkeypatch.setenv(token_key, "process-token")
    config = primary_config(profile)
    port, token = {"aurora-cp.env": (2, "profile-token"), ".env": (3, "home-token"),
                   "process": (4, "process-token")}[source]
    assert config.url == f"http://127.0.0.1:{port}"
    assert config.token == token


def test_explicit_disable_overrides_root(homes, monkeypatch):
    root, profile = homes
    (profile / ".env").write_text("HERMES_AURORA_CRON=0\n")
    assert primary_config(profile) is None
    assert primary_config(root) is not None
    (profile / ".env").unlink()
    monkeypatch.setenv("HERMES_AURORA_CRON", "0")
    assert primary_config(profile) is None
    assert live_primary_config(profile) is None
    assert primary_config(root) is None


@pytest.mark.parametrize("relative", ["elsewhere", "profiles", "profiles/alpha/nested"])
def test_no_root_fallback_outside_exact_profile(homes, relative):
    root, _ = homes
    assert primary_config(root / relative) is None


def test_no_root_dotenv_inheritance(homes):
    root, profile = homes
    (root / "aurora-cp.env").unlink()
    (root / ".env").write_text("HERMES_AURORA_PRIMARY=1\n")
    assert primary_config(root) is not None
    assert primary_config(profile) is None


def test_unactivated_resolvable_primary_fails_closed(homes):
    _, profile = homes
    with pytest.raises(StoreUnavailable, match="activation receipt"):
        live_primary_config(profile)
    assert not (profile / "cron" / "executions.db").exists()
