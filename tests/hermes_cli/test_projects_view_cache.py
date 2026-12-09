"""Display snapshots never become project lookup/write authority."""
import sqlite3
from concurrent.futures import ThreadPoolExecutor

import pytest

from persistence.core.errors import PermanentStoreError, StoreUnavailable
from hermes_cli import projects_db as pdb
from hermes_cli.project_store import views
from hermes_cli.project_store.aurora import Connection
from tests._fixtures.projects_store import connect as connect_oracle


@pytest.fixture
def bridge(tmp_path, monkeypatch):
    db = connect_oracle(tmp_path / "fixture.db")
    db.isolation_level = None
    pid = pdb.create_project(db, name="First", folders=[str(tmp_path / "one")])
    pdb.add_folder(db, pid, str(tmp_path / "two"), label="Second folder")
    archived = pdb.create_project(db, name="Archived")
    pdb.archive_project(db, archived)
    pdb.set_active(db, pid)
    state = {"revision": 1, "exec": 0, "observe": 0, "fail": False}
    db.execute("CREATE TABLE change_revisions (revision INTEGER)")
    db.execute("INSERT INTO change_revisions VALUES (1)")
    views.invalidate()

    def post(self, suffix, body, **kwargs):
        self._check_open()
        if suffix.strip("/") == "observe":
            state["observe"] += 1
            if state["fail"]:
                raise StoreUnavailable("fixture unavailable")
            return {"results": [{"rows": [[state["revision"]]]}]}
        assert suffix.strip("/") == "exec"
        assert body["read_only"] is True
        assert len(body["statements"]) == 1  # MVCC cut must not span statements
        state["exec"] += 1
        db.execute("UPDATE change_revisions SET revision=?", (state["revision"],))
        results = []
        for statement in body["statements"]:
            cursor = db.execute(statement["sql"], statement["params"])
            columns = [col[0] for col in cursor.description]
            rows = [tuple(row) for row in cursor.fetchall()]
            results.append({"columns": columns, "rows": rows, "rowcount": -1})
        return {"results": results}

    monkeypatch.setattr(Connection, "_post", post)
    try:
        yield db, pid, state
    finally:
        views.invalidate()
        db.close()


def test_unchanged_views_use_zero_exec_and_refresh_all_fields(bridge):
    db, pid, state = bridge
    conn = Connection("http://fixture", "fixture", "default")
    expected = {"projects": [p.to_dict() for p in pdb.list_projects(db, include_archived=True)],
                "active_id": pid}
    first = views.payload(conn, include_archived=True)
    assert first == expected
    assert state["exec"] == 1  # all projects, folders, active id and revision in one cut
    first["projects"][0]["folders"].clear()
    for _ in range(20):
        assert views.payload(conn, include_archived=True) == expected
    assert state["exec"] == 1
    assert len(views.payload(conn)["projects"]) == 1
    assert state["exec"] == 1  # archived filter shares the same snapshot
    pdb.update_project(db, pid, name="Changed")
    pdb.set_active(db, None)
    state["revision"] += 1
    result = views.payload(conn)
    assert result["projects"][0]["name"] == "Changed"
    assert result["active_id"] is None
    assert state["exec"] == 2
    # Writer/RMW consumers still call the uncached source, even at unchanged hint revision.
    pdb.update_project(db, pid, name="Authoritative")
    assert pdb.get_project(db, pid).name == "Authoritative"
    assert views.payload(conn)["projects"][0]["name"] == "Changed"
    views.invalidate()
    assert views.payload(conn)["projects"][0]["name"] == "Authoritative"


def test_scope_credentials_failures_and_closed_connections_are_not_cache_hits(bridge):
    _, _, state = bridge
    for url, token, profile in [("http://fixture", "first", "default"),
                                ("http://fixture", "second", "default"),
                                ("http://fixture", "first", "coder"),
                                ("http://other", "first", "default")]:
        views.payload(Connection(url, token, profile))
    assert state["exec"] == 4
    conn = Connection("http://fixture", "first", "default")
    state["fail"] = True
    with pytest.raises(StoreUnavailable, match="unavailable"):
        views.payload(conn)
    state["fail"] = False
    conn.close()
    with pytest.raises(PermanentStoreError, match="closed database"):
        views.payload(conn)


def test_sqlite_views_remain_fresh(bridge):
    db, pid, _ = bridge
    assert views.payload(db)["projects"][0]["name"] == "First"
    pdb.update_project(db, pid, name="Not cached")
    assert views.payload(db)["projects"][0]["name"] == "Not cached"


def test_warm_concurrent_readers_share_snapshot(bridge):
    _, _, state = bridge
    conn = Connection("http://fixture", "fixture", "default")
    expected = views.payload(conn)
    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(lambda _: views.payload(conn), range(32)))
    assert all(result == expected for result in results)
    assert state["exec"] == 1


def test_empty_store_preserves_active_null_and_revision(bridge):
    db, _, state = bridge
    db.execute("DELETE FROM project_folders")
    db.execute("DELETE FROM projects")
    pdb.set_active(db, None)
    conn = Connection("http://fixture", "fixture", "default")
    assert views.payload(conn) == {"projects": [], "active_id": None}
    assert views.payload(conn) == {"projects": [], "active_id": None}
    assert state["exec"] == 1


def test_snapshot_entries_are_bounded(bridge):
    _, _, state = bridge
    for i in range(129):
        views.payload(Connection("http://fixture", "fixture", f"p{i}"))
    assert state["exec"] == 129
    views.payload(Connection("http://fixture", "fixture", "p128"))
    assert state["exec"] == 129
    views.payload(Connection("http://fixture", "fixture", "p0"))
    assert state["exec"] == 130


@pytest.mark.parametrize("invalid", [True, -1, "1"])
def test_bad_revision_never_reuses_successful_snapshot(bridge, invalid):
    _, _, state = bridge
    conn = Connection("http://fixture", "fixture", "default")
    views.payload(conn)
    state["revision"] = invalid
    with pytest.raises(ValueError, match="revision"):
        views.payload(conn)


def test_transaction_reads_bypass_cached_snapshot(bridge, monkeypatch):
    db, pid, state = bridge
    conn = Connection("http://fixture", "fixture", "default")
    views.payload(conn)
    pdb.update_project(db, pid, name="Uncommitted writer")
    fresh = pdb.list_projects(db)
    monkeypatch.setattr(pdb, "list_projects", lambda *args, **kwargs: fresh)
    monkeypatch.setattr(pdb, "get_active_id", lambda conn: pid)
    conn._tx_id = "owned-transaction"
    assert views.payload(conn)["projects"][0]["name"] == "Uncommitted writer"
    assert state["exec"] == 1
