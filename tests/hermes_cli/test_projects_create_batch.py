"""Project creation is one stateless atomic request per attempt; slug races re-pick."""
import sqlite3

import pytest

from hermes_cli import projects_db
from persistence.core.errors import PermanentStoreError
from tests.hermes_cli import test_projects_stateless_writes as helpers

remote = helpers.remote


def _writes(calls):
    return [body for _, body in calls if not body.get("read_only", False) and len(body["statements"]) > 1]


def test_create_project_is_one_atomic_write_request(remote):
    conn, db, calls = remote
    pid = projects_db.create_project(conn, name="New", folders=["/a", "/b"], primary_path="/b")
    assert db.execute("SELECT primary_path FROM projects WHERE id=?", (pid,)).fetchone() == ("/b",)
    assert db.execute("SELECT path,is_primary FROM project_folders ORDER BY path").fetchall() == [("/a", 0), ("/b", 1)]
    assert len(_writes(calls)) == 1
    assert not conn.in_transaction


def test_create_project_slug_taken_by_racer_is_repicked(remote, monkeypatch):
    conn, db, _calls = remote
    real = conn.exec_batch
    state = {"raced": False}

    def refuse_first(statements, **kw):
        if not state["raced"]:
            state["raced"] = True
            db.execute("INSERT INTO projects (id,slug,name,created_at) VALUES ('r','new','R',1)")
            raise PermanentStoreError("Aurora projects HTTP 409: duplicate slug")
        return real(statements, **kw)

    monkeypatch.setattr(conn, "exec_batch", refuse_first)
    pid = projects_db.create_project(conn, name="New", folders=["/a"])
    assert db.execute("SELECT slug FROM projects WHERE id=?", (pid,)).fetchone() == ("new-2",)


def test_create_project_failure_rolls_back_project_and_folders(remote):
    conn, db, _calls = remote
    db.execute("CREATE TRIGGER refuse_folder BEFORE INSERT ON project_folders BEGIN SELECT RAISE(ABORT, 'refused'); END")
    with pytest.raises(sqlite3.IntegrityError, match="refused"):
        projects_db.create_project(conn, name="New", folders=["/a"])
    assert db.execute("SELECT id FROM projects").fetchall() == [("p",)]
    assert not db.in_transaction
