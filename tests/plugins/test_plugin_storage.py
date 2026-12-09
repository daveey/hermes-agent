"""Tests for the per-plugin durable storage convention (plugins/plugin_storage).

The contract under test: data lives under ``<hermes home>/plugin-data/<name>/``
(NOT the ``plugins/<name>/`` install tree), names that could escape the root
are rejected, and the former SQL extension refuses without touching files.
"""

from __future__ import annotations

import pytest

from hermes_constants import reset_hermes_home_override, set_hermes_home_override
from persistence import CapabilityUnsupported
from plugins.plugin_storage import plugin_data_dir, plugin_db
from tests.fixtures.dead_profile_home import MOVES, dead_named_home


@pytest.fixture
def hermes_home(tmp_path):
    token = set_hermes_home_override(str(tmp_path))
    try:
        yield tmp_path
    finally:
        reset_hermes_home_override(token)


def test_data_dir_lives_outside_the_install_tree(hermes_home):
    root = plugin_data_dir("my-plugin")

    assert root == hermes_home / "plugin-data" / "my-plugin"
    assert root.is_dir()
    # The invariant that motivated the module: data must not live under the
    # install tree that `hermes plugins remove` deletes.
    assert (hermes_home / "plugins") not in root.parents


@pytest.mark.parametrize("bad", ["", ".", "..", "../escape", "a/b", "a\\b", "x" * 65])
def test_hostile_names_are_rejected(hermes_home, bad):
    with pytest.raises(ValueError):
        plugin_data_dir(bad)


def test_plugin_db_refuses_without_touching_legacy_data(hermes_home):
    with pytest.raises(CapabilityUnsupported, match="plugin_db"):
        plugin_db("board")
    assert not (hermes_home / "plugin-data").exists()

    legacy = plugin_data_dir("board") / "data.db"
    legacy.write_bytes(b"legacy database")
    with pytest.raises(CapabilityUnsupported, match="plugin_db"):
        plugin_db("board")
    assert legacy.read_bytes() == b"legacy database"


def test_plugin_db_rejects_path_shaped_filenames(hermes_home):
    with pytest.raises(ValueError):
        plugin_db("board", filename="../outside.db")
    with pytest.raises(ValueError):
        plugin_db("board", filename="")


@pytest.mark.parametrize("move", MOVES)
def test_data_dir_refuses_a_deleted_or_renamed_profile_home(tmp_path, move):
    home = dead_named_home(tmp_path, move)
    token = set_hermes_home_override(str(home))
    try:
        with pytest.raises(FileNotFoundError, match="Named profile home does not exist"):
            plugin_data_dir("my-plugin")
    finally:
        reset_hermes_home_override(token)
    assert not home.exists()
