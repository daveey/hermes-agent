"""Folder additions serialize primary selection in a single remote batch."""
import sqlite3

import pytest

from hermes_cli import projects_db
from tests.hermes_cli import test_projects_stateless_writes as helpers

remote = helpers.remote


def test_add_folder_primary_and_label_are_one_atomic_request(remote):
    conn, database, calls = remote
    assert projects_db.add_folder(conn, "p", "/first", label="First") == "/first"
    assert database.execute("SELECT primary_path FROM projects WHERE id='p'").fetchone() == ("/first",)
    assert projects_db.add_folder(conn, "p", "/second") == "/second"
    assert database.execute("SELECT primary_path FROM projects WHERE id='p'").fetchone() == ("/first",)
    projects_db.add_folder(conn, "p", "/second", label="Second", is_primary=True)
    assert database.execute("SELECT path,label,is_primary FROM project_folders ORDER BY path").fetchall() == [
        ("/first", "First", 0), ("/second", "Second", 1),
    ]
    assert database.execute("SELECT primary_path FROM projects WHERE id='p'").fetchone() == ("/second",)
    assert sum(not body.get("read_only") for _, body in calls) == 3
    assert not conn.in_transaction


def test_add_folder_failure_rolls_back_insertion_and_primary(remote):
    conn, database, _calls = remote
    database.execute("CREATE TRIGGER refuse_primary BEFORE UPDATE ON projects BEGIN SELECT RAISE(ABORT, 'refused'); END")
    with pytest.raises(sqlite3.IntegrityError, match="refused"):
        projects_db.add_folder(conn, "p", "/new")
    assert database.execute("SELECT * FROM project_folders").fetchall() == []
    assert database.execute("SELECT primary_path FROM projects").fetchone() == (None,)
    assert not database.in_transaction


def test_add_folder_missing_project_does_not_write(remote):
    conn, database, _calls = remote
    with pytest.raises(ValueError, match="no such project"):
        projects_db.add_folder(conn, "missing", "/new")
    assert database.execute("SELECT * FROM project_folders").fetchall() == []
