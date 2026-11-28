"""Board history reads take one SQLite row per task, exactly equal to the wide-row read.

Each row the ``sqlite3`` module steps releases and re-acquires the GIL. In the hub process a
busy Python thread makes those re-acquires wait, so a cold board read stepping ~66k event rows
took 15-250 s instead of 0.2 s and held the board's refresh lock (t_01a205c88aff2581).
"""
import marshal
import sqlite3

import pytest

from hermes_cli.kanban_diagnostic_history import EventHistory
from plugins.kanban.dashboard import board_event_history as beh
from plugins.kanban.dashboard import board_read

EVENTS = """CREATE TABLE task_events (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id    TEXT NOT NULL,
    run_id     INTEGER,
    kind       TEXT NOT NULL,
    payload    TEXT,
    created_at INTEGER NOT NULL
, uid TEXT, origin_gateway TEXT)"""
RUNS = """CREATE TABLE task_runs (
    id INTEGER PRIMARY KEY AUTOINCREMENT, task_id TEXT NOT NULL, status TEXT NOT NULL,
    started_at INTEGER NOT NULL, ended_at INTEGER, summary TEXT, metadata TEXT)"""

needs_ordered = pytest.mark.skipif(not beh.ORDERED_AGGREGATES, reason="SQLite < 3.44 keeps wide reads")


class _Cursor(sqlite3.Cursor):
    """Counts rows handed to Python: each is a GIL hand-off."""
    stepped = 0

    def __next__(self):
        row = super().__next__()
        _Cursor.stepped += 1
        return row

    def fetchall(self):
        rows = super().fetchall()
        _Cursor.stepped += len(rows)
        return rows


class _Conn(sqlite3.Connection):
    def cursor(self, factory=_Cursor):  # type: ignore[override]
        return super().cursor(factory)

    def execute(self, sql, *args):
        return self.cursor().execute(sql, *args)


def _db(factory=sqlite3.Connection):
    conn = sqlite3.connect(":memory:", factory=factory)
    conn.row_factory = sqlite3.Row
    conn.execute(EVENTS)
    conn.execute(RUNS)
    return conn


def _insert(conn, task_id, payload, created_at=1, run_id=None, origin="hub", id=None):
    conn.execute("INSERT INTO task_events (id, task_id, run_id, kind, payload, created_at, uid, origin_gateway) "
                 "VALUES (?, ?, ?, 'note', ?, ?, 'u', ?)", (id, task_id, run_id, payload, created_at, origin))


def _wide(conn, table, ids):
    out = {}
    for tid in ids:
        rows = conn.execute(f"SELECT * FROM {table} WHERE task_id = ? ORDER BY id", (tid,)).fetchall()
        out[tid] = EventHistory(rows) if table == "task_events" else tuple(dict(r) for r in rows)
    return out


def _raw(histories):
    return {tid: (tuple(tuple(r.keys()) for r in h), marshal.dumps(tuple(tuple(r.values()) for r in h), 2))
            for tid, h in histories.items()}


@needs_ordered
def test_values_round_trip_exactly_and_tagged_tasks_fall_back():
    conn = _db()
    awkward = ["line\nbreak", "nul\x00inside", '{"looks":"json"}', "[1,2]", "", "\u00e9\U0001f600", "\\\"",
               "tab\tcr\r", None, "x" * 5000]
    for i, value in enumerate(awkward):
        _insert(conn, "text", value, created_at=100 - i, run_id=i or None)
    _insert(conn, "ints", "p", created_at=2 ** 62, run_id=-(2 ** 63))
    _insert(conn, "real", "p", created_at=1)
    conn.execute("UPDATE task_events SET created_at = 1.5 WHERE task_id = 'real'")
    _insert(conn, "blob", "p")
    conn.execute("UPDATE task_events SET payload = x'00ff' WHERE task_id = 'blob'")
    # id order differs from created_at order and from insertion order.
    _insert(conn, "late", "second", created_at=1, id=1000)
    _insert(conn, "late", "first", created_at=9, id=999)
    ids = ["text", "ints", "real", "blob", "late", "empty", "text"]

    _columns, packed = beh.load_rows(conn, "task_events", ids)
    assert set(packed) == {"text", "ints", "late", "empty"}  # tagged blob/real are left to wide rows

    got = board_read._rows_by_task(conn, "task_events", ids)
    assert list(got) == ["text", "ints", "real", "blob", "late", "empty"]  # caller order kept
    assert all(type(h) is EventHistory for h in got.values())
    assert _raw(got) == _raw(_wide(conn, "task_events", got))
    assert got["real"][0]["created_at"] == 1.5 and type(got["real"][0]["created_at"]) is float
    assert got["blob"][0]["payload"] == b"\x00\xff"
    assert [e["payload"] for e in got["late"]] == ["first", "second"]


@needs_ordered
def test_runs_round_trip_exactly():
    conn = _db()
    conn.executemany("INSERT INTO task_runs (task_id, status, started_at, ended_at, summary, metadata) "
                     "VALUES (?, ?, ?, ?, ?, ?)", [
                         ("a", "done", 1, 2, "multi\nline", '{"k": [1, 2]}'), ("b", "running", 3, None, None, None),
                         ("a", "crashed", 4, 5, "", "{}")])
    got = board_read._rows_by_task(conn, "task_runs", ["a", "b", "none"])
    assert set(beh.load_rows(conn, "task_runs", ["a", "b", "none"])[1]) == {"a", "b", "none"}
    assert all(type(rows) is tuple for rows in got.values())
    assert _raw(got) == _raw(_wide(conn, "task_runs", got))


@needs_ordered
def test_invalid_utf8_text_falls_back_to_wide_rows():
    conn = _db()
    _insert(conn, "bad", "x")
    conn.execute("UPDATE task_events SET payload = CAST(x'ff41' AS TEXT) WHERE task_id = 'bad'")
    _insert(conn, "surrogate", "x")  # UTF-8-encoded lone surrogate: the wide read raises on it
    conn.execute("UPDATE task_events SET payload = CAST(x'eda080' AS TEXT) WHERE task_id = 'surrogate'")
    _insert(conn, "good", "ok")
    assert set(beh.load_rows(conn, "task_events", ["bad", "surrogate", "good"])[1]) == {"good"}
    conn.text_factory = bytes  # task ids would not match: read everything as wide rows
    assert beh.load_rows(conn, "task_events", ["good"]) == ((), {})


@needs_ordered
def test_same_histories_compares_packed_and_wide_tasks():
    conn = _db()
    for tid in ("a", "b"):
        _insert(conn, tid, f"{tid}1")
        _insert(conn, tid, f"{tid}2")
    _insert(conn, "blob", "x")
    conn.execute("UPDATE task_events SET payload = x'01' WHERE task_id = 'blob'")
    histories = board_read._rows_by_task(conn, "task_events", ["a", "b", "blob", "empty"])
    assert beh.same_histories(conn, histories) == {"a": True, "b": True, "blob": True, "empty": True}
    conn.execute("UPDATE task_events SET payload = 'edited' WHERE payload = 'b2'")
    conn.execute("UPDATE task_events SET payload = x'02' WHERE task_id = 'blob'")
    _insert(conn, "empty", "new")
    assert beh.same_histories(conn, histories) == {"a": True, "b": False, "blob": False, "empty": False}


def test_cold_history_read_steps_one_row_per_task_not_per_row():
    conn = _db(_Conn)
    tasks = [f"t{i}" for i in range(3)]
    for n in range(200):
        for tid in tasks:
            _insert(conn, tid, f'{{"n": {n}}}', created_at=n)
            conn.execute("INSERT INTO task_runs (task_id, status, started_at) VALUES (?, 'done', ?)", (tid, n))
    for table in ("task_events", "task_runs"):
        _Cursor.stepped = 0
        got = board_read._rows_by_task(conn, table, tasks)
        stepped = _Cursor.stepped
        assert [len(got[t]) for t in tasks] == [200, 200, 200]
        if beh.ORDERED_AGGREGATES:
            assert stepped <= len(tasks), (table, stepped)
        assert _raw(got) == _raw(_wide(conn, table, tasks))
