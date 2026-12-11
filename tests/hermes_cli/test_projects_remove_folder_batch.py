"""Folder removal preserves primary selection without a retained HTTP transaction."""
import sqlite3

import pytest

from hermes_cli import projects_db
from tests.hermes_cli import test_projects_primary_batch as helpers

remote = helpers.remote


def test_remove_missing_and_nonprimary_leave_primary_unchanged(remote):
    conn, db, calls = remote
    assert not projects_db.remove_folder(conn, 'p', '/missing')
    assert projects_db.remove_folder(conn, 'p', '/new')
    assert db.execute('SELECT primary_path FROM projects').fetchone() == ('/old',)
    assert db.execute('SELECT path,is_primary FROM project_folders').fetchall() == [('/old', 1)]
    assert len(calls) == 2
    assert not conn.in_transaction


def test_remove_primary_promotes_oldest_and_last_clears_path(remote):
    conn, db, calls = remote
    db.execute("INSERT INTO project_folders VALUES ('p','/third',NULL,0,3)")
    assert projects_db.remove_folder(conn, 'p', '/old')
    assert db.execute('SELECT primary_path FROM projects').fetchone() == ('/new',)
    assert db.execute('SELECT path FROM project_folders WHERE is_primary=1').fetchall() == [('/new',)]
    assert projects_db.remove_folder(conn, 'p', '/new')
    assert db.execute('SELECT primary_path FROM projects').fetchone() == ('/third',)
    assert projects_db.remove_folder(conn, 'p', '/third')
    assert db.execute('SELECT primary_path FROM projects').fetchone() == (None,)
    assert db.execute('SELECT * FROM project_folders').fetchall() == []
    assert len(calls) == 3


def test_remove_failure_rolls_back_path_flags_and_deletion(remote):
    conn, db, calls = remote
    db.execute("CREATE TRIGGER refuse_delete BEFORE DELETE ON project_folders BEGIN SELECT RAISE(ABORT, 'refused'); END")
    with pytest.raises(sqlite3.IntegrityError, match='refused'):
        projects_db.remove_folder(conn, 'p', '/old')
    assert db.execute('SELECT primary_path FROM projects').fetchone() == ('/old',)
    assert db.execute('SELECT path,is_primary FROM project_folders ORDER BY path').fetchall() == [('/new', 0), ('/old', 1)]
    assert len(calls) == 1
    assert not db.in_transaction
