"""The retired SQL extension keeps its published import and refuses acquisition."""
from __future__ import annotations

import importlib.util

import pytest

from persistence import CapabilityUnsupported
from hermes_cli.plugin_validate import validate_plugin_dir
from tests.hermes_cli.test_plugin_validate_private_imports import _plugin, _private_warnings


def test_plugin_import_resolves_and_only_public_name_is_allowed(tmp_path):
    plugin = _plugin(tmp_path / "reader", {"reader.py": (
        "from hermes_cli.plugin_session import connect_tracked_readonly\n"
        "def open_db(path):\n    return connect_tracked_readonly(path)\n"
    )})
    assert _private_warnings(validate_plugin_dir(plugin)) == []
    spec = importlib.util.spec_from_file_location("reader_fixture", plugin / "reader.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    db = tmp_path / "state?#.db"
    db.write_bytes(b"legacy database")
    with pytest.raises(CapabilityUnsupported, match="connect_tracked_readonly"):
        module.open_db(db)
    assert db.read_bytes() == b"legacy database"
    private = _plugin(tmp_path / "private", {"reader.py": (
        "from hermes_cli.sqlite_safe_read import connect_tracked\n"
        "import hermes_cli.plugin_session\n"
        "from hermes_cli.plugin_session import _active_policy\n"
    )})
    warnings = ";".join(_private_warnings(validate_plugin_dir(private)))
    assert "sqlite_safe_read.connect_tracked" in warnings
    assert "plugin_session._active_policy" in warnings
    assert "reader.py:2 hermes_cli.plugin_session;" in warnings


def test_missing_database_is_not_created(tmp_path):
    from hermes_cli.plugin_session import connect_tracked_readonly

    path = tmp_path / "missing.db"
    with pytest.raises(CapabilityUnsupported, match="connect_tracked_readonly"):
        connect_tracked_readonly(path, timeout=7)
    assert not path.exists()
