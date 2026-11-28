"""Raw graph rows are acquired once per read-only source snapshot, never across traversals."""
from __future__ import annotations

import json
import sqlite3
import time
from collections import Counter

import pytest

import hermes_session_state_graph as graph
from hermes_cli import kanban_sync_client as sync


def _database(path, ids, *, owner=None, parents=()):
    with sqlite3.connect(path) as conn:
        conn.executescript(
            "CREATE TABLE tasks(id TEXT PRIMARY KEY,title TEXT,status TEXT,assignee TEXT,block_kind TEXT,"
            "human_request TEXT,current_run_id INTEGER,session_id TEXT,created_on TEXT);"
            "CREATE TABLE task_links(parent_id TEXT,child_id TEXT);"
            "CREATE TABLE task_events(id INTEGER PRIMARY KEY,task_id TEXT,kind TEXT,payload TEXT,created_at REAL);"
            "CREATE TABLE kanban_sync_state(pulled_at REAL);")
        conn.executemany("INSERT INTO tasks(id,title,status,created_on) VALUES (?,?,'ready',?)",
                         [(tid, tid, owner) for tid in ids])
        conn.executemany("INSERT INTO task_links VALUES (?,?)", parents)
        conn.execute("INSERT INTO kanban_sync_state VALUES (?)", (time.time(),))


def _root(tid, *, remote=False):
    return {"id": tid, "title": tid, "status": "ready", "board": "default",
            "key": f"remote/default/default/{tid}" if remote else f"default/{tid}",
            **({"gateway": "remote", "profile": "default"} if remote else {})}


@pytest.mark.parametrize("remote", [False, True])
def test_shared_parent_row_read_once_per_source_snapshot(tmp_path, monkeypatch, remote):
    path = tmp_path / "source.db"
    ids = [f"child{i}" for i in range(20)]
    _database(path, [*ids, "parent"], owner="remote" if remote else None,
              parents=[("parent", tid) for tid in ids])
    monkeypatch.setattr(sync, "shadow_path", lambda board: path if remote else tmp_path / "missing.db")
    calls = Counter()
    original = graph._rows

    def rows(conn, selected):
        calls.update((conn, tid) for tid in selected)
        return original(conn, selected)

    monkeypatch.setattr(graph, "_rows", rows)
    out = graph.collect_graph([_root(tid, remote=remote) for tid in ids],
                              {} if remote else {"default": path}, "local")
    parent = _root("parent", remote=remote)["key"]
    assert not out["errors"] and len(out["rows"]) == 21
    assert all(out["parents"][_root(tid, remote=remote)["key"]] == [parent] for tid in ids)
    assert out["rows"][parent]["title"] == "parent"
    assert max(calls.values()) == 1


def test_local_and_replica_same_ids_keep_distinct_snapshots(tmp_path, monkeypatch):
    live, replica = tmp_path / "live.db", tmp_path / "replica.db"
    for path, owner in [(live, None), (replica, "remote")]:
        _database(path, ["child", "parent"], owner=owner, parents=[("parent", "child")])
    with sqlite3.connect(replica) as conn:
        conn.execute("UPDATE tasks SET title='Remote parent',status='blocked' WHERE id='parent'")
        conn.execute("INSERT INTO task_events VALUES (1,'parent','blocked','{}',1)")
    monkeypatch.setattr(sync, "shadow_path", lambda board: replica)
    out = graph.collect_graph([_root("child"), _root("child", remote=True)], {"default": live}, "local")
    assert not out["errors"]
    assert out["parents"]["default/child"] == ["default/parent"]
    assert out["parents"]["remote/default/default/child"] == ["remote/default/default/parent"]
    assert out["rows"]["default/parent"]["title"] == "parent"
    assert out["rows"]["remote/default/default/parent"]["title"] == "Remote parent"
    assert out["episodes"] == {"remote/default/default/parent": "evt:1"}


def test_next_traversal_reads_changed_parent_and_ask(tmp_path, monkeypatch):
    from hermes_cli.kanban_release import ask_digest

    path = tmp_path / "live.db"
    _database(path, ["child", "parent"], parents=[("parent", "child")])
    monkeypatch.setattr(sync, "shadow_path", lambda board: tmp_path / "missing.db")
    def read():
        return graph.collect_graph([_root("child")], {"default": path}, "local")

    assert read()["episodes"] == {}
    ask = {"action": "First ask"}
    with sqlite3.connect(path) as conn:
        conn.execute("UPDATE tasks SET title='Changed',status='blocked',human_request=? WHERE id='parent'",
                     (json.dumps(ask),))
        conn.executemany("INSERT INTO task_events VALUES (?,'parent',?,'{}',?)",
                         [(1, "blocked", 1), (2, "unblocked", 2), (3, "blocked", 3)])
    out = read()
    assert not out["errors"] and out["rows"]["default/parent"]["title"] == "Changed"
    assert out["episodes"] == {"default/parent": f"evt:3/ask:{ask_digest(ask)[:16]}"}
    ask["action"] = "Changed ask"
    with sqlite3.connect(path) as conn:
        conn.execute("UPDATE tasks SET human_request=? WHERE id='parent'", (json.dumps(ask),))
    assert read()["episodes"] == {"default/parent": f"evt:3/ask:{ask_digest(ask)[:16]}"}


def test_missing_shared_parent_retains_unknown_coverage(tmp_path, monkeypatch):
    path = tmp_path / "live.db"
    _database(path, ["a", "b"], parents=[("missing", "a"), ("missing", "b")])
    monkeypatch.setattr(sync, "shadow_path", lambda board: tmp_path / "absent.db")
    out = graph.collect_graph([_root("a"), _root("b")], {"default": path}, "local")
    missing = "?/default/default/missing"
    assert out["parents"]["default/a"] == out["parents"]["default/b"] == [missing]
    assert out["rows"][missing]["partial_source_unknown"] == "dependency_source_unavailable"
    assert out["errors"] == {f"closure:{missing}": "dependency_source_unavailable"}


def test_cached_raw_rows_are_detached_and_roles_do_not_alias(tmp_path, monkeypatch):
    path = tmp_path / "source.db"
    _database(path, ["parent"], owner="remote")
    original = graph._rows
    calls = Counter()

    def rows(conn, selected):
        calls.update(selected)
        return original(conn, selected)

    monkeypatch.setattr(graph, "_rows", rows)
    with sqlite3.connect(path) as conn:
        conn.execute("PRAGMA query_only=ON")
        conn.execute("BEGIN")
        reader = graph._SnapshotRows()
        local = reader.read(conn, "parent")
        remote = reader.read(conn, "parent", remote=True)
        assert local is not None and remote is not None
        assert "gateway" not in local and remote["gateway"] == "remote"
        local["status"] = "done"
        remote["gateway"] = "wrong"
        again_local = reader.read(conn, "parent")
        again_remote = reader.read(conn, "parent", remote=True)
        assert again_local is not None and again_local["status"] == "ready"
        assert again_remote is not None and again_remote["gateway"] == "remote"
        assert reader.read(conn, "missing") is None
        assert reader.read(conn, "missing") is None
        assert reader.read(None, "parent") is None
        assert calls == {"parent": 2, "missing": 1}


def test_read_errors_are_not_memoized_as_absence(tmp_path, monkeypatch):
    path = tmp_path / "source.db"
    _database(path, ["parent"])
    original = graph._rows
    calls = []

    def rows(conn, selected):
        calls.append(selected)
        if len(calls) == 1:
            raise sqlite3.OperationalError("reader failed")
        return original(conn, selected)

    monkeypatch.setattr(graph, "_rows", rows)
    with sqlite3.connect(path) as conn:
        conn.execute("PRAGMA query_only=ON")
        conn.execute("BEGIN")
        reader = graph._SnapshotRows()
        with pytest.raises(sqlite3.OperationalError, match="reader failed"):
            reader.read(conn, "parent")
        recovered = reader.read(conn, "parent")
        assert recovered is not None and recovered["title"] == "parent"
        assert len(calls) == 2


def test_raw_row_retention_is_bounded_even_for_unvisited_fanout(tmp_path, monkeypatch):
    path = tmp_path / "source.db"
    _database(path, ["a", "b", "c"])
    monkeypatch.setattr(graph, "MAX_CLOSURE", 2)
    original = graph._rows
    calls = Counter()

    def rows(conn, selected):
        calls.update(selected)
        return original(conn, selected)

    monkeypatch.setattr(graph, "_rows", rows)
    with sqlite3.connect(path) as conn:
        conn.execute("PRAGMA query_only=ON")
        conn.execute("BEGIN")
        reader = graph._SnapshotRows()
        for tid in ["a", "b", "c", "a", "c", "missing", "missing"]:
            row = reader.read(conn, tid)
            assert (row is None) == (tid == "missing")
            assert len(reader._cache) <= 2
        assert calls == {"a": 1, "b": 1, "c": 2, "missing": 2}
