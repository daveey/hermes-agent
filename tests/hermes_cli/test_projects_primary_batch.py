"""Primary-folder changes publish atomically without retained HTTP handles."""
import sqlite3

import pytest

from hermes_cli import projects_db
from hermes_cli.project_store.aurora import Connection
from tests._fixtures.projects_store import SCHEMA_SQL


@pytest.fixture
def remote(monkeypatch):
    db = sqlite3.connect(":memory:", isolation_level=None)
    db.executescript(SCHEMA_SQL)
    db.execute("INSERT INTO projects (id,slug,name,created_at,primary_path) VALUES ('p','p','P',1,'/old')")
    db.executemany("INSERT INTO project_folders VALUES (?,?,?,?,?)", [
        ('p', '/old', None, 1, 1), ('p', '/new', None, 0, 2),
    ])
    calls = []
    conn = Connection("http://127.0.0.1:1", "fixture-only", "default")

    def post(path, body, **kwargs):
        calls.append(path)
        assert path.strip('/') == 'exec', 'must not retain an HTTP transaction'
        results = []
        try:
            db.execute('BEGIN')
            for statement in body['statements']:
                sql = statement['sql']
                if sql == 'BEGIN IMMEDIATE':
                    results.append({'columns': [], 'rows': [], 'rowcount': -1})
                    continue
                cur = db.execute(sql, statement['params'])
                results.append({'columns': [c[0] for c in cur.description or []],
                                'rows': cur.fetchall(), 'rowcount': cur.rowcount})
            db.commit()
        except BaseException:
            db.rollback()
            raise
        return {'results': results}

    monkeypatch.setattr(conn, '_post', post)
    yield conn, db, calls
    conn.close()
    db.close()


def test_set_primary_is_one_atomic_request_and_missing_is_noop(remote):
    conn, db, calls = remote
    assert projects_db.set_primary(conn, 'p', '/new')
    assert db.execute('SELECT primary_path FROM projects').fetchone() == ('/new',)
    assert db.execute('SELECT path FROM project_folders WHERE is_primary=1').fetchall() == [('/new',)]
    assert not projects_db.set_primary(conn, 'p', '/missing')
    assert db.execute('SELECT primary_path FROM projects').fetchone() == ('/new',)
    assert db.execute('SELECT path FROM project_folders WHERE is_primary=1').fetchall() == [('/new',)]
    assert len(calls) == 2
    assert not conn.in_transaction


def test_set_primary_failure_rolls_back_all_statements(remote):
    conn, db, calls = remote
    db.execute("CREATE TRIGGER refuse_primary BEFORE UPDATE ON projects BEGIN SELECT RAISE(ABORT, 'refused'); END")
    with pytest.raises(sqlite3.IntegrityError, match='refused'):
        projects_db.set_primary(conn, 'p', '/new')
    assert db.execute('SELECT primary_path FROM projects').fetchone() == ('/old',)
    assert db.execute('SELECT path FROM project_folders WHERE is_primary=1').fetchall() == [('/old',)]
    assert len(calls) == 1
    assert not db.in_transaction
