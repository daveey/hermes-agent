"""Aurora get_messages applies ``limit`` after inactive filtering, like SQLite."""

from __future__ import annotations

import pytest

from hermes_cli import aurora_sessions
from hermes_state_messages_aurora import SessionMessagesAuroraMixin


class _Probe(SessionMessagesAuroraMixin):
    _aurora_primary = True

    def _aurora_profile_name(self):
        return "probe-profile"


def _rows(n=12):
    # ids 1..n; every even id is inactive (rewound) and interleaved with active rows.
    return [{"id": i, "active": 0 if i % 2 == 0 else 1} for i in range(1, n + 1)]


def _fake_api(monkeypatch, rows, calls):
    def get_messages(session_id, *, limit, offset, order, after_id, **kwargs):
        calls.append({"limit": limit, "offset": offset, "order": order, "after_id": after_id})
        if after_id is not None:
            page = [r for r in rows if r["id"] > after_id][:limit]
        elif order == "latest":
            page = rows[::-1][offset:offset + limit][::-1]
        else:
            page = rows[offset:offset + limit]
        return {"messages": [dict(r) for r in page]}

    monkeypatch.setattr(aurora_sessions, "get_messages", get_messages)


def test_latest_limit_returns_n_active_rows_across_inactive_interleave(monkeypatch):
    calls = []
    _fake_api(monkeypatch, _rows(), calls)
    got = _Probe().get_messages("s", limit=4, latest=True)
    assert [m["id"] for m in got] == [5, 7, 9, 11]
    # Bounded: pages are never requested larger than the rows still needed.
    assert all(c["limit"] <= 4 for c in calls)


def test_oldest_limit_returns_n_active_rows_across_inactive_interleave(monkeypatch):
    _fake_api(monkeypatch, _rows(), [])
    assert [m["id"] for m in _Probe().get_messages("s", limit=3)] == [1, 3, 5]


def test_after_id_cursor_limit_returns_n_active_rows(monkeypatch):
    calls = []
    _fake_api(monkeypatch, _rows(), calls)
    got = _Probe().get_messages("s", limit=3, after_id=2)
    assert [m["id"] for m in got] == [3, 5, 7]
    assert calls[0]["after_id"] == 2


def test_fewer_active_rows_than_limit_stops_at_end(monkeypatch):
    calls = []
    _fake_api(monkeypatch, _rows(6), calls)
    got = _Probe().get_messages("s", limit=10, latest=True)
    assert [m["id"] for m in got] == [1, 3, 5]
    assert len(calls) == 1


def test_limit_none_returns_all_active_and_include_inactive_keeps_all(monkeypatch):
    _fake_api(monkeypatch, _rows(), [])
    assert [m["id"] for m in _Probe().get_messages("s")] == [1, 3, 5, 7, 9, 11]
    assert len(_Probe().get_messages("s", include_inactive=True, limit=5)) == 5


@pytest.mark.parametrize("latest", [False, True])
@pytest.mark.parametrize("offset", [0, 2, 6, 20])
@pytest.mark.parametrize("limit", [2, None])
@pytest.mark.parametrize("visibility", [{}, {"include_inactive": True}, {"include_compacted": True}])
def test_offset_counts_visible_rows(monkeypatch, latest, offset, limit, visibility):
    rows = _rows()
    rows[3]["compacted"] = 1
    _fake_api(monkeypatch, rows, [])
    visible = [r for r in rows if visibility.get("include_inactive") or r["active"]
               or (visibility.get("include_compacted") and r.get("compacted"))]
    ordered = visible[::-1] if latest else visible
    expected = ordered[offset:] if limit is None else ordered[offset:offset + limit]
    if latest:
        expected = expected[::-1]
    got = _Probe().get_messages("s", limit=limit, offset=offset, latest=latest, **visibility)
    assert [m["id"] for m in got] == [m["id"] for m in expected]


def test_cursor_ignores_offset_and_latest(monkeypatch):
    _fake_api(monkeypatch, _rows(), [])
    got = _Probe().get_messages("s", limit=2, offset=20, latest=True, after_id=2)
    assert [m["id"] for m in got] == [3, 5]


@pytest.mark.parametrize("latest", [False, True])
def test_unfiltered_large_offset_uses_one_request(monkeypatch, latest):
    rows = [{"id": i, "active": 1} for i in range(1, 10002)]
    calls = []
    _fake_api(monkeypatch, rows, calls)
    got = _Probe().get_messages("s", limit=1, offset=10000, latest=latest, include_inactive=True)
    assert [m["id"] for m in got] == ([1] if latest else [10001])
    assert len(calls) == 1
    assert calls[0]["offset"] == 10000
    assert calls[0]["limit"] == 1


@pytest.mark.parametrize("latest", [False, True])
@pytest.mark.parametrize("offset", [1, 10000])
@pytest.mark.parametrize("include_compacted", [False, True])
def test_filtered_offset_scans_bounded_batches(monkeypatch, latest, offset, include_compacted):
    rows = _rows(20003)
    rows[3]["compacted"] = 1
    visible = [r for r in rows if r["active"] or (include_compacted and r.get("compacted"))]
    expected = (visible[::-1] if latest else visible)[offset]
    calls = []
    _fake_api(monkeypatch, rows, calls)
    got = _Probe().get_messages(
        "s", limit=1, offset=offset, latest=latest, include_compacted=include_compacted,
    )
    assert [m["id"] for m in got] == [expected["id"]]
    # A tiny result limit must not turn a prefix scan into one HTTP call per row.
    assert len(calls) <= (2 * offset) // 500 + 1
    assert calls[0]["offset"] == 0
    assert all(1 <= c["limit"] <= 500 for c in calls)


def test_compacted_rows_kept_when_requested(monkeypatch):
    rows = [{"id": 1, "active": 0, "compacted": 1}, {"id": 2, "active": 0}, {"id": 3, "active": 1}]
    _fake_api(monkeypatch, rows, [])
    got = _Probe().get_messages("s", include_compacted=True, limit=2)
    assert [m["id"] for m in got] == [1, 3]
