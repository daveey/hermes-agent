"""Project single-statement writes need no retained HTTP transaction."""
import sqlite3

import pytest

from hermes_cli import projects_db
from hermes_cli.project_store.aurora import Connection
from persistence.core.errors import StoreUnavailable
from tests._fixtures.projects_store import SCHEMA_SQL


@pytest.fixture
def remote(monkeypatch):
    database = sqlite3.connect(":memory:", isolation_level=None)
    database.executescript(SCHEMA_SQL)
    database.execute("INSERT INTO projects (id,slug,name,created_at) VALUES ('p','p','before',1)")
    calls = []
    conn = Connection("http://127.0.0.1:1", "fixture-only", "default")

    def post(path, body, **kwargs):
        calls.append((path, body))
        assert path.strip("/") == "exec", "must not retain an HTTP transaction"
        results = []
        try:
            for statement in body["statements"]:
                cursor = database.execute(statement["sql"], statement["params"])
                results.append({"columns": [c[0] for c in cursor.description or []],
                                "rows": cursor.fetchall(), "rowcount": cursor.rowcount})
            database.commit()
        except BaseException:
            database.rollback()
            raise
        return {"results": results}

    monkeypatch.setattr(conn, "_post", post)
    yield conn, database, calls
    conn.close()
    database.close()


def test_update_archive_restore_delete_use_single_request(remote):
    conn, database, calls = remote
    assert projects_db.update_project(conn, "p", name="after")
    assert database.execute("SELECT name FROM projects").fetchone() == ("after",)
    assert projects_db.archive_project(conn, "p")
    assert database.execute("SELECT archived FROM projects").fetchone() == (1,)
    assert projects_db.restore_project(conn, "p")
    assert projects_db.delete_project(conn, "p")
    assert not projects_db.delete_project(conn, "missing")
    assert len(calls) == 5
    assert not conn.in_transaction
    assert not database.in_transaction


def test_active_pointer_set_and_clear_use_single_request(remote):
    conn, database, calls = remote
    projects_db.set_active(conn, "p")
    assert database.execute("SELECT value FROM project_meta WHERE key='active_id'").fetchone() == ("p",)
    projects_db.set_active(conn, None)
    assert database.execute("SELECT value FROM project_meta WHERE key='active_id'").fetchone() is None
    assert len(calls) == 2
    assert not conn.in_transaction


def test_unknown_write_outcome_is_not_replayed(remote, monkeypatch):
    conn, database, calls = remote
    original = conn._post

    def lost_ack(path, body, **kwargs):
        original(path, body, **kwargs)
        raise StoreUnavailable("lost response")

    monkeypatch.setattr(conn, "_post", lost_ack)
    with pytest.raises(StoreUnavailable, match="lost response"):
        projects_db.update_project(conn, "p", name="committed")
    assert database.execute("SELECT name FROM projects").fetchone() == ("committed",)
    assert len(calls) == 1
