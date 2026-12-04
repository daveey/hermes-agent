"""Published read-only SQLite opener preserves core connection-lifecycle tracking."""
from __future__ import annotations

import importlib.util
import sqlite3
import subprocess
import sys
import threading
from contextlib import closing

import pytest

from hermes_cli import sqlite_safe_read as safe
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
    with closing(sqlite3.connect(db)) as setup:
        setup.execute("CREATE TABLE t(x)")
    with closing(module.open_db(db)) as conn:
        assert conn.execute("SELECT count(*) FROM t").fetchone() == (0,)
        assert safe.has_live_connection(db)
        assert safe.read_header_bytes_preopen(db) is None
        with pytest.raises(sqlite3.OperationalError, match="readonly"):
            conn.execute("INSERT INTO t VALUES (1)")
    assert not safe.has_live_connection(db)
    assert safe.read_header_bytes_preopen(db).startswith(b"SQLite format 3")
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
    with pytest.raises(sqlite3.OperationalError):
        connect_tracked_readonly(path)
    assert not path.exists()
    assert not safe.has_live_connection(path)


def test_delegates_to_core_with_explicit_tracking_path(tmp_path, monkeypatch):
    from hermes_cli.plugin_session import connect_tracked_readonly

    calls = []
    sentinel = object()
    monkeypatch.setattr(safe, "connect_tracked", lambda *a, **kw: calls.append((a, kw)) or sentinel)
    path = tmp_path / "state?#.db"
    assert connect_tracked_readonly(path, timeout=7) is sentinel
    assert calls == [((path.resolve().as_uri() + "?mode=ro",), {
        "tracking_path": path.resolve(), "uri": True, "timeout": 7,
    })]


_HOLDER = """import sqlite3, sys
c = sqlite3.connect(sys.argv[1], isolation_level=None)
c.execute('CREATE TABLE t(x)')
c.execute('BEGIN EXCLUSIVE')
print('HELD', flush=True)
sys.stdin.read()
c.close()
"""


def test_locked_open_does_not_block_other_tracked_connections(tmp_path):
    from hermes_cli.plugin_session import connect_tracked_readonly

    db = tmp_path / "state.db"
    holder = subprocess.Popen([sys.executable, "-c", _HOLDER, str(db)],
                              stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
    errors = []
    opened = threading.Event()

    def reader():
        try:
            with closing(connect_tracked_readonly(db, timeout=30)):
                assert safe.has_live_connection(db)
                with closing(safe.connect_tracked(tmp_path / "other.db")):
                    opened.set()
        except BaseException as exc:
            errors.append(exc)

    worker = threading.Thread(target=reader)
    try:
        assert holder.stdout.readline().strip() == "HELD"
        worker.start()
        assert opened.wait(5), "opening read-only must not read a locked schema under the lifecycle lock"
    finally:
        holder.stdin.close()
        holder.wait(10)
        holder.stdout.close()
        if worker.ident is not None:
            worker.join(10)
    assert not worker.is_alive()
    assert errors == []
    assert not safe.has_live_connection(db)


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX permits unlinking an open WAL")
def test_deleted_wal_open_remains_tracked_without_schema_reads(tmp_path):
    from hermes_cli.plugin_session import connect_tracked_readonly

    db = tmp_path / "state.db"
    with closing(safe.connect_tracked(db)) as keeper:
        keeper.execute("PRAGMA journal_mode=WAL")
        keeper.execute("CREATE TABLE t(x)")
        keeper.commit()
        wal = tmp_path / "state.db-wal"
        assert wal.exists()
        wal.unlink()
        # Do not query a split WAL generation. Like connect_tracked, opening/tracking itself
        # must not inspect the schema or repair/recreate the deleted sidecar.
        with closing(connect_tracked_readonly(db)):
            assert not wal.exists()
            assert safe.has_live_connection(db)
            assert safe.read_header_bytes_preopen(db) is None
            assert safe.read_header_bytes_preopen(wal) is None
        assert safe.has_live_connection(db)  # the existing keeper still owns its descriptors
    assert not safe.has_live_connection(db)
