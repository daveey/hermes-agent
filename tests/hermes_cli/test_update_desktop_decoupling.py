"""Tests for Bug 1D: decoupling headless/hub/CLI updates from Desktop Electron builds."""

from __future__ import annotations

import argparse
from unittest.mock import patch

from hermes_cli.source_build import build_update_products, desktop_build_opted_out
from hermes_cli.subcommands.update import build_update_parser


def test_update_parser_supports_no_desktop_build():
    root = argparse.ArgumentParser()
    sub = root.add_subparsers()
    build_update_parser(sub, cmd_update=lambda _a: None)
    ns = root.parse_args(["update", "--no-desktop-build"])
    assert ns.no_desktop_build is True


def test_desktop_build_opted_out_flags_env_and_config(monkeypatch):
    assert desktop_build_opted_out(argparse.Namespace(no_desktop_build=True)) is True

    monkeypatch.setenv("HERMES_UPDATE_NO_DESKTOP_BUILD", "1")
    assert desktop_build_opted_out(argparse.Namespace(no_desktop_build=False)) is True

    monkeypatch.delenv("HERMES_UPDATE_NO_DESKTOP_BUILD", raising=False)
    with patch("hermes_cli.config.load_config", return_value={}):
        assert desktop_build_opted_out(None) is False

    with patch("hermes_cli.config.load_config", return_value={"desktop": {"build": False}}):
        assert desktop_build_opted_out(None) is True

    with patch("hermes_cli.config.load_config", return_value={"update": {"desktop": False}}):
        assert desktop_build_opted_out(None) is True


def test_build_update_products_skips_desktop_workspace_when_opted_out(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_UPDATE_NO_DESKTOP_BUILD", "1")
    seen_workspaces: list[tuple[str, ...]] = []
    built_desktop: list[bool] = []

    monkeypatch.setattr("hermes_cli.main_install_repair._install_configured_features_missing_deps", lambda _r: None)
    monkeypatch.setattr("hermes_cli.update_stage.publish_stage", lambda _s: None)
    monkeypatch.setattr("hermes_cli.source_build.source_frontends", lambda _r: ("web",))
    monkeypatch.setattr("hermes_cli.source_build.source_build_env", lambda **kw: {"PATH": "/usr/bin"})
    monkeypatch.setattr(
        "hermes_cli.source_build.prepare_source_dependencies",
        lambda _r, selected, **kw: seen_workspaces.append(tuple(selected)),
    )
    monkeypatch.setattr("hermes_cli.source_build.source_product_current", lambda _r, _p, _o: True)
    monkeypatch.setattr("hermes_cli.source_build._build_desktop_product", lambda *a: built_desktop.append(True))
    monkeypatch.setattr("hermes_cli.memory_provider_migration.migrate_all_homes", lambda: None)
    monkeypatch.setattr("hermes_cli.left_core_migration.migrate_all_homes", lambda: None)

    build_update_products(tmp_path, desktop=True)
    assert seen_workspaces == [("web",)]
    assert built_desktop == []
