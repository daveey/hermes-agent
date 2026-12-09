"""Direct SQLite writers must not strand cards on an Aurora default board."""
from tests._fixtures.kanban_sqlite import local_kanban_oracle
import os
import sqlite3
from unittest.mock import patch

import pytest

from tests._fixtures.kanban_sqlite import kanban_db as kb, kanban_db_connect as kbc
from hermes_cli import aurora_kanban


@pytest.mark.parametrize("nested", [False, True])
def test_live_default_refuses_before_transaction(tmp_path, monkeypatch, nested):
    monkeypatch.setattr(kb, "kanban_home", lambda: tmp_path)
    conn = sqlite3.connect(tmp_path / "kanban.db", isolation_level=None)
    conn.execute("CREATE TABLE probe (value TEXT)")
    if nested:
        conn.execute("BEGIN")
    with patch.object(aurora_kanban, "is_enabled", return_value=True):
        with pytest.raises(RuntimeError, match="Aurora.*SQLite"):
            with kbc.write_txn(conn, allow_nested=nested):
                conn.execute("INSERT INTO probe VALUES ('stranded')")
    assert conn.execute("SELECT count(*) FROM probe").fetchone()[0] == 0
    assert conn.in_transaction == nested
    conn.close()


@pytest.mark.parametrize("filename,enabled", [("other.db", True), ("kanban.db", False), (":memory:", True)])
def test_nonlive_or_disabled_remains_writable(tmp_path, monkeypatch, filename, enabled):
    monkeypatch.setattr(kb, "kanban_home", lambda: tmp_path)
    conn = sqlite3.connect(filename if filename == ":memory:" else tmp_path / filename, isolation_level=None)
    conn.execute("CREATE TABLE probe (value TEXT)")
    with patch.object(aurora_kanban, "is_enabled", return_value=enabled):
        with kbc.write_txn(conn):
            conn.execute("INSERT INTO probe VALUES ('local')")
    assert conn.execute("SELECT count(*) FROM probe").fetchone()[0] == 1
    conn.close()


@pytest.mark.parametrize("mutation", [
    lambda c: kb.create_task(c, title="must not strand", idempotency_key="old-local"),
    lambda c: kb.add_comment(c, "missing", "test", "must not strand"),
    lambda c: kb.complete_task(c, "missing", result="must not strand"),
    lambda c: kb.block_task(c, "missing", reason="must not strand"),
])
def test_public_mutations_refuse_raw_live_connection(tmp_path, monkeypatch, mutation):
    monkeypatch.setattr(kb, "kanban_home", lambda: tmp_path)
    conn = sqlite3.connect(tmp_path / "kanban.db", isolation_level=None)
    with patch.object(aurora_kanban, "is_enabled", return_value=True):
        with pytest.raises(RuntimeError, match="Aurora.*SQLite"):
            mutation(conn)
    assert conn.execute("SELECT count(*) FROM sqlite_master").fetchone()[0] == 0
    conn.close()


@pytest.mark.parametrize("opener", [kbc.connect, kbc.init_db])
@pytest.mark.parametrize("exists", [False, True])
def test_live_default_open_never_initializes(tmp_path, monkeypatch, opener, exists):
    monkeypatch.setattr(kb, "kanban_home", lambda: tmp_path)
    live = tmp_path / "kanban.db"
    if exists:
        conn = sqlite3.connect(live)
        conn.execute("CREATE TABLE probe (value TEXT)")
        conn.close()
    before = live.read_bytes() if exists else None
    with patch.object(aurora_kanban, "is_enabled", return_value=True):
        with pytest.raises(RuntimeError, match="Aurora.*SQLite"):
            opener(live)
    assert (live.read_bytes() if live.exists() else None) == before


def test_symlink_to_live_board_refuses(tmp_path, monkeypatch):
    monkeypatch.setattr(kb, "kanban_home", lambda: tmp_path)
    live = tmp_path / "kanban.db"
    conn = sqlite3.connect(live)
    conn.close()
    alias = tmp_path / "alias.db"
    alias.symlink_to(live)
    conn = sqlite3.connect(alias)
    with patch.object(aurora_kanban, "is_enabled", return_value=True):
        with pytest.raises(RuntimeError, match="Aurora.*SQLite"):
            with kbc.write_txn(conn):
                pytest.fail("must not enter transaction")
    conn.close()


@pytest.fixture
def disposable_board(tmp_path, monkeypatch):
    monkeypatch.setattr(kb, "kanban_home", lambda: tmp_path)
    monkeypatch.setenv("HERMES_AURORA_KANBAN", "0")
    live = tmp_path / "kanban.db"
    conn = kbc.connect(live)
    task = kb.create_task(conn, title="disposable review task")
    conn.close()
    monkeypatch.setenv("HERMES_AURORA_KANBAN", "1")
    assert aurora_kanban.is_enabled()
    return live, task


def _open_attached(main_target, live):
    conn = sqlite3.connect(main_target, isolation_level=None)
    conn.execute("ATTACH DATABASE ? AS legacy", (str(live),))
    return conn


def _open_hardlink(live, tmp_path):
    alias = tmp_path / "alias.db"
    os.link(live, alias)
    return sqlite3.connect(alias, isolation_level=None)


def _deny_pragma_database_list(code):
    return lambda action, arg1, _arg2, _db, _trigger: (
        code if action == sqlite3.SQLITE_PRAGMA and arg1 == "database_list" else sqlite3.SQLITE_OK
    )


def _build_adverse_connection(flavor, live, tmp_path):
    openers = {
        "attached_memory": lambda: _open_attached(":memory:", live),
        "attached_file": lambda: _open_attached(tmp_path / "scratch.db", live),
        "hardlink": lambda: _open_hardlink(live, tmp_path),
    }
    conn = openers.get(flavor, lambda: sqlite3.connect(live, isolation_level=None))()
    mutators = {
        "bytes": lambda c: setattr(c, "text_factory", bytes),
        "custom_text_factory": lambda c: setattr(c, "text_factory", lambda _raw: ""),
        "dict": lambda c: setattr(
            c, "row_factory", lambda cur, row: {col[0]: val for col, val in zip(cur.description, row)}
        ),
        "hidden_database_list": lambda c: c.set_authorizer(_deny_pragma_database_list(sqlite3.SQLITE_DENY)),
        "ignored_database_list": lambda c: c.set_authorizer(_deny_pragma_database_list(sqlite3.SQLITE_IGNORE)),
    }
    if flavor in mutators:
        mutators[flavor](conn)
    return conn


@pytest.mark.parametrize(
    "flavor",
    [
        "normal",
        "bytes",
        "dict",
        "hidden_database_list",
        "ignored_database_list",
        "custom_text_factory",
        "attached_memory",
        "attached_file",
        "hardlink",
    ],
)
def test_public_comment_must_refuse_live_board(disposable_board, tmp_path, flavor):
    live, tid = disposable_board
    conn = _build_adverse_connection(flavor, live, tmp_path)
    try:
        with pytest.raises(RuntimeError, match="Aurora.*SQLite"):
            kb.add_comment(conn, tid, "independent-review", "must refuse")
    finally:
        conn.close()
    with sqlite3.connect(live) as verify:
        count = verify.execute("SELECT count(*) FROM task_comments WHERE task_id=?", (tid,)).fetchone()[0]
        events = verify.execute(
            "SELECT count(*) FROM task_events WHERE task_id=? AND kind='commented'",
            (tid,),
        ).fetchone()[0]
    assert count == events == 0


def _prepare_opener_candidate(flavor, live, tmp_path):
    def _make_symlink():
        alias = tmp_path / "alias.db"
        alias.symlink_to(live)
        return alias

    def _make_hardlink():
        alias = tmp_path / "alias.db"
        os.link(live, alias)
        return alias

    def _make_corrupt():
        live.write_bytes(b"not a sqlite database\n")
        return live

    builders = {
        "direct": lambda: live,
        "symlink": _make_symlink,
        "hardlink": _make_hardlink,
        "corrupt": _make_corrupt,
    }
    return builders[flavor]()


@pytest.mark.parametrize("opener", [kbc.connect, kbc.init_db, kbc.repair_db])
@pytest.mark.parametrize("flavor", ["direct", "symlink", "hardlink", "corrupt"])
def test_openers_preserve_files_before_refusal(disposable_board, tmp_path, opener, flavor):
    live, _ = disposable_board
    candidate = _prepare_opener_candidate(flavor, live, tmp_path)
    before = {p.name: p.read_bytes() for p in tmp_path.iterdir() if p.is_file()}
    with pytest.raises(RuntimeError, match="Aurora.*SQLite"):
        opener(candidate)
    after = {p.name: p.read_bytes() for p in tmp_path.iterdir() if p.is_file()}
    assert after == before


def test_nondefault_connection_and_write_control(disposable_board, tmp_path):
    _live, _ = disposable_board
    conn = kbc.connect(tmp_path / "other.db")
    try:
        task = kb.create_task(conn, title="ordinary local control")
        kb.add_comment(conn, task, "review", "healthy")
        assert len(kb.list_comments(conn, task)) == 1
    finally:
        conn.close()
