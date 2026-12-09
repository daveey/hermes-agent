"""Cron opt-in is independent of other Aurora stores and home-scoped."""
from __future__ import annotations

from persistence.core.errors import StoreUnavailable, PermanentStoreError

import json
import os
import sqlite3

import pytest

from cron.storage.config import live_primary_config, primary_config


@pytest.fixture
def home(tmp_path, monkeypatch):
    for key in ("HERMES_AURORA_CRON", "HERMES_AURORA_PRIMARY"):
        monkeypatch.delenv(key, raising=False)
    root = tmp_path / "root"
    root.mkdir()
    monkeypatch.setattr("hermes_constants.get_default_hermes_root", lambda: root)
    return root


@pytest.mark.parametrize("primary", ["0", "1", None])
@pytest.mark.parametrize("cron", ["0", "1"])
def test_store_switch_overrides_global(home, monkeypatch, primary, cron):
    if primary is not None:
        monkeypatch.setenv("HERMES_AURORA_PRIMARY", primary)
    monkeypatch.setenv("HERMES_AURORA_CRON", cron)
    before = dict(os.environ)
    assert (primary_config(home) is not None) == (cron == "1")
    assert dict(os.environ) == before


@pytest.mark.parametrize("source", ["process", ".env", "aurora-cp.env"])
def test_owning_home_cron_overrides_inherited_global(home, monkeypatch, source):
    monkeypatch.setenv("HERMES_AURORA_PRIMARY", "0")
    (home / "aurora-cp.env").write_text("HERMES_AURORA_CRON=1\n")
    if source != "aurora-cp.env":
        (home / ".env").write_text("HERMES_AURORA_CRON=0\n")
    if source == "process":
        monkeypatch.setenv("HERMES_AURORA_CRON", "1")
    assert (primary_config(home) is not None) == (source != ".env")
    assert os.environ["HERMES_AURORA_PRIMARY"] == "0"


def test_direct_existing_profiles_only(home):
    (home / "aurora-cp.env").write_text("HERMES_AURORA_CRON=1\n")
    profile = home / "profiles" / "alpha"
    profile.mkdir(parents=True)
    assert primary_config(profile) is not None
    assert primary_config(home / "profiles" / "absent") is None
    assert primary_config(profile / "nested") is None
    (profile / ".env").write_text("HERMES_AURORA_CRON=0\n")
    assert primary_config(profile) is None


def test_scoped_selection_still_requires_matching_receipt(home, monkeypatch):
    monkeypatch.setenv("HERMES_AURORA_PRIMARY", "0")
    (home / ".env").write_text("HERMES_AURORA_CRON=1\nHERMES_AURORA_KANBAN=1\n")
    config = primary_config(home)
    assert config is not None
    receipt = home / "cron-aurora-primary.json"
    with pytest.raises(StoreUnavailable, match="receipt"):
        live_primary_config(home)
    receipt.write_text(json.dumps({"version": 1, "scope": "foreign"}))
    with pytest.raises(StoreUnavailable, match="receipt"):
        live_primary_config(home)
    receipt.write_text(json.dumps({"version": 1, "scope": config.scope}))
    assert live_primary_config(home) == config
    assert os.environ["HERMES_AURORA_PRIMARY"] == "0"
    assert "HERMES_AURORA_KANBAN" not in os.environ


def test_invalid_cron_declaration_refuses_not_global_fallback(home, monkeypatch):
    monkeypatch.setenv("HERMES_AURORA_PRIMARY", "1")
    monkeypatch.setenv("HERMES_AURORA_CRON", "typo")
    with pytest.raises(StoreUnavailable, match="HERMES_AURORA_CRON"):
        primary_config(home)


@pytest.mark.parametrize("phase", ["catching-up", "unknown", [], {}])
def test_pending_or_malformed_phase_refuses(home, monkeypatch, phase):
    monkeypatch.setenv("HERMES_AURORA_CRON", "1")
    selected = primary_config(home)
    (home / "cron-aurora-primary.json").write_text(json.dumps(
        {"version": 1, "scope": selected.scope, "phase": phase}))
    with pytest.raises(StoreUnavailable, match="catch-up"):
        live_primary_config(home)


def test_duplicate_receipt_keys_refuse(home, monkeypatch):
    monkeypatch.setenv("HERMES_AURORA_CRON", "1")
    selected = primary_config(home)
    (home / "cron-aurora-primary.json").write_text(
        '{"version":1,"scope":"foreign","scope":' + json.dumps(selected.scope) + '}')
    with pytest.raises(StoreUnavailable, match="receipt"):
        live_primary_config(home)


def test_no_unrelated_configuration_initialization(home, monkeypatch):
    import hermes_cli.config

    def forbidden(*args, **kwargs):
        pytest.fail("cron selector initialized unrelated global configuration")

    monkeypatch.setattr(hermes_cli.config, "load_config", forbidden)
    monkeypatch.setenv("HERMES_AURORA_PRIMARY", "0")
    (home / ".env").write_text("HERMES_AURORA_CRON=1\n")
    assert primary_config(home) is not None

