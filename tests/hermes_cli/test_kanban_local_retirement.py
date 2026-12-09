"""The retired board cannot be reopened through any legacy selector or direct API.

Historical local-storage invariants are exercised separately against the explicit
``tests._fixtures.kanban_sqlite`` oracle. These tests exercise production imports.
"""
from __future__ import annotations

import argparse
from pathlib import Path
import sqlite3

import pytest

from hermes_cli import kanban
from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_connect as kbc
from hermes_cli import kanban_db_dispatch as kbd
from hermes_cli import kanban_db_notify as kbn
from hermes_cli import kanban_transfer


@pytest.fixture
def retired_home(tmp_path, monkeypatch):
    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    # Retained bytes need not be a valid database: production must not inspect,
    # repair, quarantine or truncate them before refusing the removed backend.
    for relative in ("kanban.db", "kanban.db-wal", "kanban/boards/local/kanban.db"):
        path = home / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"retained historical bytes\x00\xff")
    before = {p.relative_to(home): p.read_bytes() for p in home.rglob("*") if p.is_file()}
    attempts = []

    def refuse(*args, **kwargs):
        attempts.append((args, kwargs))
        raise AssertionError("Retired Kanban attempted an engine open")

    monkeypatch.setattr(sqlite3, "connect", refuse)
    yield home
    assert attempts == []
    after = {p.relative_to(home): p.read_bytes() for p in home.rglob("*") if p.is_file()}
    assert after == before


@pytest.mark.parametrize("flag", [None, "0", "1"])
@pytest.mark.parametrize("selection", ["default", "explicit", "pin", "board"])
def test_local_openers_refuse_before_any_file_access(retired_home, monkeypatch, flag, selection):
    if flag is None:
        monkeypatch.delenv("HERMES_AURORA_KANBAN", raising=False)
    else:
        monkeypatch.setenv("HERMES_AURORA_KANBAN", flag)
    kwargs = {}
    if selection == "explicit":
        kwargs["db_path"] = retired_home / "kanban.db"
    elif selection == "pin":
        monkeypatch.setenv("HERMES_KANBAN_DB", str(retired_home / "kanban/boards/local/kanban.db"))
    elif selection == "board":
        kwargs["board"] = "local"
    for opener in (kbc.connect, kbc.init_db, kbc.repair_db):
        with pytest.raises(RuntimeError, match="retired"):
            opener(**kwargs)
    with pytest.raises(RuntimeError, match="retired"), kbc.connect_closing(**kwargs):
        pytest.fail("Removed backend yielded a connection")


def test_legacy_mutations_and_dispatch_refuse_without_using_connection(retired_home):
    class NoConnection:
        def __getattr__(self, name):
            raise AssertionError(f"Removed backend touched connection.{name}")

    conn = NoConnection()
    operations = (
        lambda: kb.create_task(conn, title="not local"),
        lambda: kb.add_comment(conn, "t_deadbeef", "fixture", "not local"),
        lambda: kb.complete_task(conn, "t_deadbeef", result="not local"),
        lambda: kb.get_task(conn, "t_deadbeef"),
        lambda: kbd.dispatch_once(conn),
        lambda: kbn.list_notify_subs(conn, "t_deadbeef"),
        lambda: kb.create_board("new-local"),
        lambda: kanban_transfer.export_board("default", retired_home / "export.tar.gz"),
    )
    for operation in operations:
        with pytest.raises(RuntimeError, match="retired"):
            operation()
    with pytest.raises(RuntimeError, match="retired"), kbc.write_txn(conn):
        pytest.fail("Removed backend entered a transaction")


def test_unconfigured_cli_refuses_instead_of_initializing_local_board(retired_home, monkeypatch, capsys):
    from hermes_cli import aurora_kanban, control_plane

    monkeypatch.setattr(aurora_kanban, "is_enabled", lambda: False)
    monkeypatch.setattr(control_plane, "configured_url", lambda: None)
    args = argparse.Namespace(kanban_action="list", json=True)
    assert kanban.kanban_command(args) == 2
    assert "local Kanban storage has been retired" in capsys.readouterr().err
