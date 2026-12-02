"""Descending offset pages must not re-count rows shifted by concurrent appends."""

import pytest

from hermes_cli import aurora_sessions
from hermes_state_messages_aurora import SessionMessagesAuroraMixin


class _Probe(SessionMessagesAuroraMixin):
    _aurora_primary = True

    def _aurora_profile_name(self):
        return "paging-probe"


def _install_api(monkeypatch, rows, *, appends=()):
    calls = []

    # Explicit supported client signature: there is no before_id/snapshot cursor.
    def get_messages(session_id, *, profile_name, limit, offset, order,
                     after_id, channel, include_ancestors,
                     include_inactive=False, include_compacted=False):
        assert len(calls) < 100, "pagination failed to finish"
        calls.append(dict(limit=limit, offset=offset, order=order, after_id=after_id))
        if len(calls) > 1 and len(calls) - 2 < len(appends):
            rows.extend(dict(row) for row in appends[len(calls) - 2])
        if after_id is not None:
            page = [r for r in rows if r["id"] > after_id][:limit]
        elif order == "latest":
            page = rows[::-1][offset:offset + limit][::-1]
        else:
            page = rows[offset:offset + limit]
        return {"messages": [dict(r) for r in page]}

    monkeypatch.setattr(aurora_sessions, "get_messages", get_messages)
    return calls


@pytest.mark.parametrize("append_count", [0, 1, 4])
def test_latest_filtered_page_does_not_repeat_shifted_row(monkeypatch, append_count):
    rows = [{"id": i, "active": int(i in (2, 3))} for i in range(1, 5)]
    calls = _install_api(monkeypatch, rows, appends=[
        [{"id": i, "active": 1} for i in range(5, 5 + append_count)],
    ])
    got = _Probe().get_messages("s", latest=True, limit=2)
    assert [r["id"] for r in got] == [2, 3]
    assert all(c["limit"] <= 2 and c["order"] == "latest" for c in calls)


@pytest.mark.parametrize("limit", [2, None])
@pytest.mark.parametrize("offset", [0, 1, 400, 700, 2000])
@pytest.mark.parametrize("visibility", [{}, {"include_compacted": True}, {"include_inactive": True}])
def test_latest_append_preserves_snapshot_visible_offset(monkeypatch, limit, offset, visibility):
    # More than one API page even for the unbounded and offset scans (500 rows).
    rows = [{"id": i * 3, "active": int(i % 3 != 0), "compacted": int(i % 6 == 0)}
            for i in range(1, 1005)]
    if limit == 2 and offset == 0 and not visibility.get("include_inactive"):
        rows[-1]["active"] = 0
    visible = [r for r in rows if visibility.get("include_inactive") or r["active"]
               or (visibility.get("include_compacted") and r["compacted"])]
    expected = visible[::-1][offset:]
    if limit is not None:
        expected = expected[:limit]
    calls = _install_api(monkeypatch, rows, appends=[
        [{"id": 4000, "active": 1}],
        [{"id": 4003, "active": 1}, {"id": 4006, "active": 1}],
    ])
    got = _Probe().get_messages("s", latest=True, limit=limit, offset=offset, **visibility)
    assert [r["id"] for r in got] == [r["id"] for r in expected[::-1]]
    assert len({r["id"] for r in got}) == len(got)
    assert all(c["limit"] <= 500 for c in calls)


def test_latest_empty_and_zero_limit(monkeypatch):
    calls = _install_api(monkeypatch, [])
    assert _Probe().get_messages("s", latest=True, limit=0) == []
    assert calls == []
    assert _Probe().get_messages("s", latest=True, limit=2) == []
    assert len(calls) == 1


def test_latest_unfiltered_large_offset_stays_single_bounded_request(monkeypatch):
    rows = [{"id": i} for i in range(1, 10002)]
    calls = _install_api(monkeypatch, rows)
    got = _Probe().get_messages("s", latest=True, include_inactive=True, offset=10000, limit=1)
    assert [r["id"] for r in got] == [1]
    assert calls == [dict(limit=1, offset=10000, order="latest", after_id=None)]


def test_after_id_keeps_forward_cursor_semantics(monkeypatch):
    rows = [{"id": i, "active": int(i % 2 == 0)} for i in range(1, 7)]
    calls = _install_api(monkeypatch, rows, appends=[[{"id": 7, "active": 1}]])
    got = _Probe().get_messages("s", latest=True, offset=100, after_id=1, limit=3)
    assert [r["id"] for r in got] == [2, 4, 6]
    assert [c["after_id"] for c in calls] == [1, 4, 5]
