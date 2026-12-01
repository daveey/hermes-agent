"""Aurora client-filtered session listing separates LIMIT/OFFSET paging from pinned backfill.

The control plane appends off-page pinned sessions to the offset-zero response only. Those
rows are not part of the LIMIT/OFFSET window, so advancing the page offset by the length of
that response skips ordinary sessions and later repeats the pins.
"""

from __future__ import annotations

from collections import Counter

import pytest

from hermes_cli import aurora_sessions
from hermes_state_sessions_aurora import SessionSessionsAuroraMixin

_NOOP_PAIRS = [("irrelevant", "irrelevant")]


class _Probe(SessionSessionsAuroraMixin):
    _aurora_primary = True

    def _aurora_profile_name(self):
        return "probe-profile"


def _fake_cp(monkeypatch, pinned_positions, total=1200):
    rows = [
        {"id": f"s{i:04d}", "pinned": i in pinned_positions, "source": "cli"}
        for i in range(total)
    ]
    calls = []

    def list_sessions(*, offset, limit, include_pinned, **kwargs):
        calls.append({"offset": offset, "limit": limit, "include_pinned": include_pinned})
        page = [dict(r) for r in rows[offset:offset + limit]]
        # The control plane backfills off-page pins onto the offset-zero response only.
        if include_pinned and offset == 0:
            seen = {r["id"] for r in page}
            page += [dict(r) for r in rows if r["pinned"] and r["id"] not in seen]
        return {"sessions": page, "total": len(rows)}

    monkeypatch.setattr(aurora_sessions, "list_sessions", list_sessions)
    return rows, calls


def test_off_page_pins_do_not_skip_or_duplicate_across_pages(monkeypatch):
    rows, calls = _fake_cp(monkeypatch, {700, 900})
    got = _Probe().list_sessions_rich(
        limit=5000, include_pinned=True, exclude_source_pairs=_NOOP_PAIRS,
    )
    assert Counter(r["id"] for r in got) == Counter(r["id"] for r in rows), calls
    assert [c["offset"] for c in calls] == [0, 500, 1000]


def test_ordinary_order_preserved_and_each_pin_returned_once(monkeypatch):
    _, calls = _fake_cp(monkeypatch, {700, 900})
    got = _Probe().list_sessions_rich(
        limit=5000, include_pinned=True, exclude_source_pairs=_NOOP_PAIRS,
    )
    assert [r["id"] for r in got] == [f"s{i:04d}" for i in range(1200)]
    assert calls[0]["include_pinned"] is True


def test_pins_inside_and_outside_first_window_each_appear_once(monkeypatch):
    rows, _ = _fake_cp(monkeypatch, {5, 1100})
    got = _Probe().list_sessions_rich(
        limit=5000, include_pinned=True, exclude_source_pairs=_NOOP_PAIRS,
    )
    assert Counter(r["id"] for r in got) == Counter(r["id"] for r in rows)


def test_client_side_window_is_applied_after_paging(monkeypatch):
    _fake_cp(monkeypatch, {700, 900})
    got = _Probe().list_sessions_rich(
        limit=3, offset=498, include_pinned=True, exclude_source_pairs=_NOOP_PAIRS,
    )
    assert [r["id"] for r in got] == ["s0498", "s0499", "s0500"]
    tail = _Probe().list_sessions_rich(
        limit=10, offset=1195, include_pinned=True, exclude_source_pairs=_NOOP_PAIRS,
    )
    assert [r["id"] for r in tail] == [f"s{i:04d}" for i in range(1195, 1200)]


@pytest.mark.parametrize("pins", [set(), {700, 900}])
def test_without_include_pinned_no_backfill_is_requested(monkeypatch, pins):
    rows, calls = _fake_cp(monkeypatch, pins)
    got = _Probe().list_sessions_rich(
        limit=5000, include_pinned=False, exclude_source_pairs=_NOOP_PAIRS,
    )
    assert [r["id"] for r in got] == [r["id"] for r in rows]
    assert not any(c["include_pinned"] for c in calls)


def test_unfiltered_path_forwards_offset_limit_and_pins_unchanged(monkeypatch):
    _, calls = _fake_cp(monkeypatch, {700})
    got = _Probe().list_sessions_rich(limit=10, offset=20, include_pinned=True)
    assert calls == [{"offset": 20, "limit": 10, "include_pinned": True}]
    assert [r["id"] for r in got] == [f"s{i:04d}" for i in range(20, 30)]
