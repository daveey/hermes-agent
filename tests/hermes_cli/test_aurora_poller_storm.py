"""Regression tests for Aurora session/kanban poller storm fixes.

Covers:
1. Short-TTL + single-flight coalescing cache in ``hermes_cli.aurora_sessions``
   (>10x fewer HTTP requests on repeated/concurrent reads, immediate write
   invalidation, generation fencing, pinned & multi-profile isolation).
2. ``tui_gateway.change_watcher._sessions_sig`` per-profile throttle
   (13 profiles x 6 ticks -> 13 HTTP calls instead of 78) plus heartbeat
   ``last_activity_at`` exclusion.
3. ``hermes_cli.aurora_kanban`` + ``aurora_kanban_panel`` card read caching,
   single-flight coalescing, write invalidation, and multi-session open-board
   collapse in ``session_tasks_for_panel``.

Every test here runs inside ``poller_reads()``: caching is opt-in for display
pollers only (fresh-by-default reads are covered in test_aurora_fresh_reads.py).
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import threading
from typing import Any

import httpx
import pytest

from hermes_cli import aurora_kanban as ak
from hermes_cli import aurora_sessions
from hermes_cli.aurora_read_cache import poller_reads
from tui_gateway import server as tui_server


@pytest.fixture(autouse=True)
def _poller_scope():
    with poller_reads():
        yield


def _scoped(fn):
    """Worker threads do not inherit contextvars; re-enter the poller scope there."""

    def _run(*args, **kwargs):
        with poller_reads():
            return fn(*args, **kwargs)

    return _run


class _CountingSessionsCP:
    """Thread-safe in-memory Aurora control plane for cache & coalescing tests."""

    def __init__(self, *, hold_list: threading.Event | None = None) -> None:
        self.lock = threading.Lock()
        self.sessions: dict[str, dict[str, Any]] = {}
        self.requests: list[tuple[str, str, dict[str, str]]] = []
        self.hold_list = hold_list
        self.list_entered = threading.Event()

    def handler(self, request: httpx.Request) -> httpx.Response:
        method = request.method
        path = request.url.path
        params = dict(request.url.params)
        with self.lock:
            self.requests.append((method, path, params))

        if method == "GET" and path == "/v1/sessions":
            with self.lock:
                rows = [dict(r) for r in self.sessions.values()]
            self.list_entered.set()
            if self.hold_list is not None:
                self.hold_list.wait(timeout=5.0)
            prof = params.get("profile_name")
            if prof and prof != "all":
                rows = [r for r in rows if r.get("profile_name") == prof]
            archived = params.get("archived", "exclude")
            if archived == "exclude":
                rows = [r for r in rows if not r.get("archived")]
            elif archived == "only":
                rows = [r for r in rows if r.get("archived")]
            inc_pinned = params.get("include_pinned", "true").lower() == "true"
            if not inc_pinned:
                rows = [r for r in rows if not r.get("pinned")]
            profile_totals: dict[str, int] = {}
            for r in rows:
                p = str(r.get("profile_name") or "default")
                profile_totals[p] = profile_totals.get(p, 0) + 1
            rows.sort(key=lambda r: (bool(r.get("pinned")), r.get("last_activity_at") or ""), reverse=True)
            limit = int(params.get("limit", "20"))
            return httpx.Response(
                200,
                json={
                    "sessions": rows[:limit],
                    "total": len(rows),
                    "profile_totals": profile_totals,
                    "limit": limit,
                    "offset": int(params.get("offset", "0")),
                },
            )

        if path.startswith("/v1/sessions/"):
            sid = path.split("/v1/sessions/", 1)[1].split("/", 1)[0]
            if method == "GET" and path == f"/v1/sessions/{sid}":
                with self.lock:
                    row = self.sessions.get(sid)
                    snap = dict(row) if row is not None else None
                if snap is None:
                    return httpx.Response(404, json={"detail": "not found"})
                return httpx.Response(200, json={"session": snap, "lineage_ids": [sid]})
            if method == "PUT" and path == f"/v1/sessions/{sid}":
                body = request.read()
                patch = httpx.Response(200, content=body).json() if body else {}
                with self.lock:
                    row = self.sessions.setdefault(
                        sid,
                        {
                            "id": sid,
                            "profile_name": patch.get("profile_name") or "default",
                            "source": "desktop",
                            "title": "",
                            "started_at": "2026-12-01T00:00:00+00:00",
                            "last_activity_at": "2026-12-01T00:00:00+00:00",
                            "message_count": 0,
                            "archived": False,
                            "pinned": False,
                        },
                    )
                    row.update(patch)
                    snap = dict(row)
                return httpx.Response(200, json={"session": snap})
            if method == "POST" and path == f"/v1/sessions/{sid}/messages":
                with self.lock:
                    row = self.sessions[sid]
                    row["message_count"] = int(row.get("message_count") or 0) + 1
                return httpx.Response(200, json={"message": {"id": 42}})
            if method == "DELETE" and path == f"/v1/sessions/{sid}":
                with self.lock:
                    existed = self.sessions.pop(sid, None) is not None
                return httpx.Response(200, json={"deleted": existed})

        return httpx.Response(404, json={"detail": f"unhandled {method} {path}"})


@pytest.fixture
def _sessions_cp(monkeypatch):
    cp = _CountingSessionsCP()
    client = httpx.Client(base_url="http://127.0.0.1:8780", transport=httpx.MockTransport(cp.handler))
    monkeypatch.setenv("HERMES_AURORA_PRIMARY", "1")
    monkeypatch.setenv("HERMES_AURORA_SESSIONS", "1")
    aurora_sessions.set_http_client_for_tests(client)
    try:
        yield cp
    finally:
        aurora_sessions.set_http_client_for_tests(None)
        client.close()


def test_list_and_get_session_cache_reduces_http_by_more_than_10x(_sessions_cp):
    cp = _sessions_cp
    cp.sessions["s-1"] = {
        "id": "s-1",
        "profile_name": "default",
        "source": "desktop",
        "title": "Alpha",
        "started_at": "2026-12-01T00:00:00+00:00",
        "last_activity_at": "2026-12-01T01:00:00+00:00",
        "message_count": 3,
        "archived": False,
        "pinned": True,
    }

    for _ in range(20):
        res = aurora_sessions.list_sessions(profile_name="default", limit=5, order="last_activity", archived="all")
        assert len(res["sessions"]) == 1
        # Mutating caller copy must not leak into subsequent cache hits.
        res["sessions"][0]["title"] = "MUTATED"

    list_calls = [r for r in cp.requests if r[0] == "GET" and r[1] == "/v1/sessions"]
    assert len(list_calls) == 1
    fresh = aurora_sessions.list_sessions(profile_name="default", limit=5, order="last_activity", archived="all")
    assert fresh["sessions"][0]["title"] == "Alpha"

    for _ in range(20):
        row = aurora_sessions.get_session("s-1", profile_name="default")
        assert row is not None and row["title"] == "Alpha"
        row["title"] = "MUTATED"

    get_calls = [r for r in cp.requests if r[0] == "GET" and r[1] == "/v1/sessions/s-1"]
    assert len(get_calls) == 1


def test_concurrent_list_sessions_single_flight_coalesces(monkeypatch):
    release = threading.Event()
    cp = _CountingSessionsCP(hold_list=release)
    cp.sessions["s-1"] = {
        "id": "s-1",
        "profile_name": "default",
        "source": "desktop",
        "title": "Coalesced",
        "started_at": "2026-12-01T00:00:00+00:00",
        "last_activity_at": "2026-12-01T01:00:00+00:00",
        "message_count": 1,
        "archived": False,
        "pinned": False,
    }
    client = httpx.Client(base_url="http://127.0.0.1:8780", transport=httpx.MockTransport(cp.handler))
    aurora_sessions.set_http_client_for_tests(client)
    try:
        with ThreadPoolExecutor(max_workers=12) as pool:
            futs = [
                pool.submit(
                    _scoped(aurora_sessions.list_sessions),
                    profile_name="default",
                    limit=20,
                    order="last_activity",
                    archived="exclude",
                )
                for _ in range(12)
            ]
            assert cp.list_entered.wait(timeout=3.0)
            release.set()
            results = [f.result(timeout=5.0) for f in futs]

        assert all(r["total"] == 1 and r["sessions"][0]["id"] == "s-1" for r in results)
        list_calls = [r for r in cp.requests if r[0] == "GET" and r[1] == "/v1/sessions"]
        assert len(list_calls) == 1
    finally:
        aurora_sessions.set_http_client_for_tests(None)
        client.close()


def test_writes_invalidate_session_and_list_cache_immediately(_sessions_cp):
    cp = _sessions_cp
    cp.sessions["s-1"] = {
        "id": "s-1",
        "profile_name": "default",
        "source": "desktop",
        "title": "Before",
        "started_at": "2026-12-01T00:00:00+00:00",
        "last_activity_at": "2026-12-01T01:00:00+00:00",
        "message_count": 1,
        "archived": False,
        "pinned": False,
    }

    assert aurora_sessions.get_session("s-1")["title"] == "Before"
    assert aurora_sessions.list_sessions(profile_name="default")["sessions"][0]["title"] == "Before"

    # Upsert must invalidate both get_session and list_sessions immediately.
    aurora_sessions.primary_upsert_session("s-1", title="After", pinned=True)
    assert aurora_sessions.get_session("s-1")["title"] == "After"
    listed = aurora_sessions.list_sessions(profile_name="default")["sessions"]
    assert listed[0]["title"] == "After" and listed[0]["pinned"] is True

    # Message append invalidates immediately.
    aurora_sessions.primary_append_message("s-1", role="user", content="hello")
    assert aurora_sessions.get_session("s-1")["message_count"] == 2

    # Delete invalidates immediately; 404 is not negatively cached.
    assert aurora_sessions.primary_delete_session("s-1") is True
    assert aurora_sessions.get_session("s-1") is None
    aurora_sessions.primary_upsert_session("s-1", title="Recreated")
    assert aurora_sessions.get_session("s-1")["title"] == "Recreated"


def test_generation_fence_blocks_stale_inflight_read_after_write():
    release = threading.Event()
    cp = _CountingSessionsCP(hold_list=release)
    cp.sessions["s-1"] = {
        "id": "s-1",
        "profile_name": "default",
        "source": "desktop",
        "title": "Old",
        "started_at": "2026-12-01T00:00:00+00:00",
        "last_activity_at": "2026-12-01T01:00:00+00:00",
        "message_count": 1,
        "archived": False,
        "pinned": False,
    }
    client = httpx.Client(base_url="http://127.0.0.1:8780", transport=httpx.MockTransport(cp.handler))
    aurora_sessions.set_http_client_for_tests(client)
    try:
        with ThreadPoolExecutor(max_workers=2) as pool:
            stale_fut = pool.submit(_scoped(aurora_sessions.list_sessions), profile_name="default")
            assert cp.list_entered.wait(timeout=3.0)
            # Write completes while the old list_sessions HTTP call is still in flight.
            aurora_sessions.primary_upsert_session("s-1", title="New")
            release.set()
            assert stale_fut.result(timeout=5.0)["sessions"][0]["title"] == "Old"

        # Next read must NOT receive the stale pre-write response from cache.
        fresh = aurora_sessions.list_sessions(profile_name="default")
        assert fresh["sessions"][0]["title"] == "New"
    finally:
        aurora_sessions.set_http_client_for_tests(None)
        client.close()


def test_pinned_and_multi_profile_queries_keep_distinct_cache_keys(_sessions_cp):
    cp = _sessions_cp
    cp.sessions["s-def-pin"] = {
        "id": "s-def-pin",
        "profile_name": "default",
        "source": "desktop",
        "title": "Pinned default",
        "started_at": "2026-12-01T00:00:00+00:00",
        "last_activity_at": "2026-12-01T01:00:00+00:00",
        "message_count": 2,
        "archived": False,
        "pinned": True,
    }
    cp.sessions["s-def-norm"] = {
        "id": "s-def-norm",
        "profile_name": "default",
        "source": "desktop",
        "title": "Normal default",
        "started_at": "2026-12-01T00:00:00+00:00",
        "last_activity_at": "2026-12-01T02:00:00+00:00",
        "message_count": 2,
        "archived": False,
        "pinned": False,
    }
    cp.sessions["s-work"] = {
        "id": "s-work",
        "profile_name": "work",
        "source": "desktop",
        "title": "Work thread",
        "started_at": "2026-12-01T00:00:00+00:00",
        "last_activity_at": "2026-12-01T03:00:00+00:00",
        "message_count": 5,
        "archived": False,
        "pinned": False,
    }

    with_pin = aurora_sessions.list_sessions(profile_name="default", include_pinned=True)
    without_pin = aurora_sessions.list_sessions(profile_name="default", include_pinned=False)
    work_only = aurora_sessions.list_sessions(profile_name="work", include_pinned=True)
    all_profs = aurora_sessions.list_sessions(profile_name=None, include_pinned=True)

    assert [s["id"] for s in with_pin["sessions"]] == ["s-def-pin", "s-def-norm"]
    assert [s["id"] for s in without_pin["sessions"]] == ["s-def-norm"]
    assert [s["id"] for s in work_only["sessions"]] == ["s-work"]
    assert all_profs["profile_totals"] == {"default": 2, "work": 1}


def _watch_13_profiles(tmp_path, monkeypatch):
    homes = [tmp_path] + [tmp_path / "profiles" / f"profile-{i:02d}" for i in range(1, 13)]
    monkeypatch.setattr(tui_server, "_watcher_home", lambda: homes[0])
    monkeypatch.setattr(tui_server, "_served_profile_homes", homes[1:])
    monkeypatch.setattr(tui_server, "SESSION_DIGEST_MIN_S", 3.0)
    tui_server._sessions_db_sig_cache.clear()
    tui_server._sessions_digest_at.clear()
    clock = [1000.0]
    monkeypatch.setattr(tui_server.time, "monotonic", lambda: clock[0])
    return clock


def _row(sid: str, profile: str, *, title: str, at: str, count: int = 1) -> dict[str, Any]:
    return {
        "id": sid,
        "profile_name": profile,
        "source": "desktop",
        "title": title,
        "started_at": "2026-12-01T00:00:00+00:00",
        "last_activity_at": at,
        "message_count": count,
        "archived": False,
        "pinned": False,
    }


def test_change_watcher_aurora_throttles_per_profile_and_ignores_heartbeats(tmp_path, monkeypatch, _sessions_cp):
    cp = _sessions_cp
    cp.sessions["s-1"] = _row("s-1", "default", title="Initial", at="2026-12-01T01:00:00+00:00")
    cp.sessions["s-2"] = _row("s-2", "profile-07", title="Other profile", at="2026-12-01T01:05:00+00:00", count=4)
    clock = _watch_13_profiles(tmp_path, monkeypatch)

    # 6 ticks at 0.5s intervals across 13 profiles: previously 78 HTTP requests,
    # now one throttled query per watched profile (13).
    sig0 = tui_server._sessions_sig()
    for _ in range(5):
        clock[0] += 0.5
        assert tui_server._sessions_sig() == sig0

    list_calls = [r for r in cp.requests if r[0] == "GET" and r[1] == "/v1/sessions"]
    assert len(list_calls) == 13
    assert {c[2].get("profile_name") for c in list_calls} == {"default"} | {f"profile-{i:02d}" for i in range(1, 13)}

    # Heartbeat-only last_activity_at bump after throttle window must NOT change sig.
    cp.sessions["s-1"]["last_activity_at"] = "2026-12-01T02:00:00+00:00"
    aurora_sessions.invalidate_session_cache()
    clock[0] += 3.5
    assert tui_server._sessions_sig() == sig0
    assert len([r for r in cp.requests if r[0] == "GET" and r[1] == "/v1/sessions"]) == 26

    # Real metadata change (title / message_count / pinned) DOES move sig on next window.
    aurora_sessions.primary_upsert_session("s-1", title="Renamed")
    clock[0] += 3.5
    assert tui_server._sessions_sig() != sig0


def test_change_watcher_aurora_sees_profile_change_outside_global_top_20(tmp_path, monkeypatch, _sessions_cp):
    """A quiet profile's top-5 session must still fire sessions.changed when 20+ busier
    sessions in another profile would crowd it out of any single global top-N query."""
    cp = _sessions_cp
    for i in range(25):
        cp.sessions[f"busy-{i}"] = _row(f"busy-{i}", "default", title=f"Busy {i}", at=f"2026-12-01T10:{i:02d}:00+00:00")
    cp.sessions["quiet"] = _row("quiet", "profile-03", title="Quiet", at="2026-11-01T00:00:00+00:00")
    clock = _watch_13_profiles(tmp_path, monkeypatch)

    sig0 = tui_server._sessions_sig()
    cp.sessions["quiet"]["title"] = "Quiet renamed elsewhere"
    aurora_sessions.invalidate_session_cache()
    clock[0] += 3.5
    assert tui_server._sessions_sig() != sig0


def test_aurora_kanban_panel_collapses_open_session_fanout_and_caches_card_detail():
    calls: list[tuple[str, str, dict[str, Any]]] = []
    cards = [
        {
            "id": "t_parent",
            "title": "Parent task",
            "status": "running",
            "lane": "hermes",
            "owning_session_id": "sess-0",
            "unmet_dependencies": 0,
        },
        {
            "id": "t_child",
            "title": "Child waiting on parent",
            "status": "ready",
            "lane": "hermes",
            "owning_session_id": "sess-1",
            "unmet_dependencies": 1,
        },
    ]

    class CountingKanbanClient(ak.AuroraKanbanClient):
        def __init__(self) -> None:
            super().__init__("http://127.0.0.1:8780")

        def _request(self, method: str, path: str, *, query=None, body=None):  # type: ignore[override]
            calls.append((method, path, dict(query or {})))
            if method == "GET" and path == "/v1/cards":
                return {"cards": [dict(c) for c in cards]}
            if method == "GET" and path == "/v1/cards/t_child":
                return {"card": dict(cards[1]), "runs": [], "comments": [], "dependencies": ["t_parent"]}
            if method == "GET" and path == "/v1/cards/t_parent":
                return {"card": dict(cards[0]), "runs": [], "comments": [], "dependencies": []}
            if method == "PATCH" and path == "/v1/cards/t_child":
                cards[1]["title"] = body["title"]
                return {"card": dict(cards[1])}
            return {}

    cli = CountingKanbanClient()
    sids = [f"sess-{i}" for i in range(10)]

    # 10 sessions in one call -> 1 open-board list call + 1 detail call for unmet dep
    # (parent t_parent is resolved from open_cards without an extra GET /v1/cards/t_parent).
    rows = ak.session_tasks_for_panel(sids, ["ready", "running", "blocked"], client=cli)
    assert {r["id"] for r in rows} == {"t_parent", "t_child"}
    child = next(r for r in rows if r["id"] == "t_child")
    assert child["upstream"]["id"] == "t_parent"
    assert len([c for c in calls if c[0] == "GET" and c[1] == "/v1/cards"]) == 1
    assert len([c for c in calls if c[0] == "GET" and c[1] == "/v1/cards/t_parent"]) == 0

    # 15 repeated detail reads hit cache (0 additional HTTP calls for t_child).
    for _ in range(15):
        det = ak.session_card_detail_for_panel("t_child", client=cli)
        assert det is not None and det["detail"]["task"]["title"] == "Child waiting on parent"
    assert len([c for c in calls if c[0] == "GET" and c[1] == "/v1/cards/t_child"]) == 1

    # Write immediately invalidates cached card detail.
    cli.update_card("t_child", {"title": "Child updated"})
    det2 = ak.session_card_detail_for_panel("t_child", client=cli)
    assert det2 is not None and det2["detail"]["task"]["title"] == "Child updated"
    assert len([c for c in calls if c[0] == "GET" and c[1] == "/v1/cards/t_child"]) == 2


def test_get_card_404_negative_cache_reduces_http_and_preserves_error():
    calls: list[tuple[str, str]] = []

    class MissingCardClient(ak.AuroraKanbanClient):
        def __init__(self) -> None:
            super().__init__("http://127.0.0.1:8780")

        def _request(self, method: str, path: str, *, query=None, body=None):  # type: ignore[override]
            calls.append((method, path))
            raise ak.AuroraKanbanError(
                404,
                f"HTTP 404 {method} {path}: card not found",
                detail={"detail": "card not found"},
            )

    ak.invalidate_card_cache()
    cli = MissingCardClient()
    for _ in range(25):
        with pytest.raises(ak.AuroraKanbanError) as exc_info:
            cli.get_card("t_missing")
        assert exc_info.value.status == 404
        assert exc_info.value.status_code == 404
        assert "card not found" in str(exc_info.value)
        assert exc_info.value.detail == {"detail": "card not found"}
        # Mutating caller's error detail must not leak into subsequent cached 404s.
        exc_info.value.detail["detail"] = "MUTATED"

    assert calls == [("GET", "/v1/cards/t_missing")]


def test_get_card_404_concurrent_threads_single_flight_coalesce():
    calls: list[tuple[str, str]] = []
    entered = threading.Event()
    release = threading.Event()

    class SlowMissingCardClient(ak.AuroraKanbanClient):
        def __init__(self) -> None:
            super().__init__("http://127.0.0.1:8780")

        def _request(self, method: str, path: str, *, query=None, body=None):  # type: ignore[override]
            calls.append((method, path))
            entered.set()
            release.wait(timeout=5.0)
            raise ak.AuroraKanbanError(404, f"HTTP 404 {method} {path}: missing", detail="missing")

    ak.invalidate_card_cache()
    cli = SlowMissingCardClient()

    def _call() -> int | None:
        try:
            cli.get_card("t_concurrent_404")
        except ak.AuroraKanbanError as exc:
            return exc.status
        return None

    with ThreadPoolExecutor(max_workers=8) as pool:
        futs = [pool.submit(_scoped(_call)) for _ in range(8)]
        assert entered.wait(timeout=3.0)
        release.set()
        statuses = [f.result(timeout=5.0) for f in futs]

    assert statuses == [404] * 8
    assert len(calls) == 1


def test_get_card_404_evicted_on_create_and_invalidate_and_generation_fenced():
    cards: dict[str, dict[str, Any]] = {}
    calls: list[tuple[str, str]] = []
    hold_get = threading.Event()
    get_entered = threading.Event()
    use_hold = [False]

    class MutableCardClient(ak.AuroraKanbanClient):
        def __init__(self) -> None:
            super().__init__("http://127.0.0.1:8780")

        def _request(self, method: str, path: str, *, query=None, body=None):  # type: ignore[override]
            calls.append((method, path))
            if method == "GET" and path.startswith("/v1/cards/"):
                cid = path.split("/v1/cards/", 1)[1]
                snap = dict(cards[cid]) if cid in cards else None
                if use_hold[0]:
                    get_entered.set()
                    hold_get.wait(timeout=5.0)
                if snap is None:
                    raise ak.AuroraKanbanError(404, f"HTTP 404 GET {path}: not found")
                return {"card": snap, "runs": [], "comments": [], "dependencies": []}
            if method == "POST" and path == "/v1/cards":
                cid = str(body["id"])
                cards[cid] = {"id": cid, "title": body.get("title", "created"), "status": "ready"}
                return {"card": dict(cards[cid])}
            return {}

    ak.invalidate_card_cache()
    cli = MutableCardClient()

    # 1. Cached 404 is evicted immediately by create_card().
    with pytest.raises(ak.AuroraKanbanError) as exc_info:
        cli.get_card("t_born_later")
    assert exc_info.value.status == 404
    cli.create_card({"id": "t_born_later", "title": "Now exists"})
    got = cli.get_card("t_born_later")
    assert got["card"]["title"] == "Now exists"

    # 2. Cached 404 is evicted immediately by invalidate_card_cache().
    with pytest.raises(ak.AuroraKanbanError):
        cli.get_card("t_manual_evict")
    cards["t_manual_evict"] = {"id": "t_manual_evict", "title": "Appeared", "status": "ready"}
    ak.invalidate_card_cache("t_manual_evict")
    assert cli.get_card("t_manual_evict")["card"]["title"] == "Appeared"

    # 3. Generation fence: an in-flight stale 404 started before create_card() must not
    #    populate the negative cache after create_card() completes.
    use_hold[0] = True
    with ThreadPoolExecutor(max_workers=2) as pool:
        stale_fut = pool.submit(_scoped(cli.get_card), "t_raced")
        assert get_entered.wait(timeout=3.0)
        cli.create_card({"id": "t_raced", "title": "Created mid-flight"})
        use_hold[0] = False
        hold_get.set()
        with pytest.raises(ak.AuroraKanbanError) as stale_exc:
            stale_fut.result(timeout=5.0)
        assert stale_exc.value.status == 404

    # Subsequent read sees the created card live instead of a poisoned 404.
    assert cli.get_card("t_raced")["card"]["title"] == "Created mid-flight"


@pytest.mark.parametrize("status_code", [500, 502, 503, 429, 401, 403, None])
def test_get_card_non_404_errors_are_never_negative_cached(status_code):
    calls: list[tuple[str, str]] = []

    class TransientErrorClient(ak.AuroraKanbanClient):
        def __init__(self) -> None:
            super().__init__("http://127.0.0.1:8780")

        def _request(self, method: str, path: str, *, query=None, body=None):  # type: ignore[override]
            calls.append((method, path))
            raise ak.AuroraKanbanError(status_code, f"transient failure {status_code}")

    ak.invalidate_card_cache()
    cli = TransientErrorClient()
    for _ in range(5):
        with pytest.raises(ak.AuroraKanbanError) as exc_info:
            cli.get_card("t_transient")
        assert exc_info.value.status == status_code

    assert len(calls) == 5


def test_get_card_404_negative_cache_bounded_lru_and_ttl(monkeypatch):
    from hermes_cli.aurora_read_cache import BoundedTTLCache

    now = [100.0]
    bounded = BoundedTTLCache(max_entries=4, clock=lambda: now[0])
    monkeypatch.setattr(ak, "_CARD_404_CACHE", bounded)
    monkeypatch.setattr(ak, "CARD_404_TTL_S", 15.0)

    calls: list[str] = []

    class MissingManyClient(ak.AuroraKanbanClient):
        def __init__(self) -> None:
            super().__init__("http://127.0.0.1:8780")

        def _request(self, method: str, path: str, *, query=None, body=None):  # type: ignore[override]
            calls.append(path)
            raise ak.AuroraKanbanError(404, f"HTTP 404 GET {path}: missing")

    cli = MissingManyClient()
    for i in range(6):
        with pytest.raises(ak.AuroraKanbanError):
            cli.get_card(f"t_lru_{i}")

    assert len(bounded) == 4
    assert len(calls) == 6

    # Most recent 4 entries (t_lru_2..5) hit cache without HTTP calls.
    for i in range(2, 6):
        with pytest.raises(ak.AuroraKanbanError):
            cli.get_card(f"t_lru_{i}")
    assert len(calls) == 6

    # Evicted oldest entry (t_lru_0) triggers a live HTTP call again.
    with pytest.raises(ak.AuroraKanbanError):
        cli.get_card("t_lru_0")
    assert len(calls) == 7
    assert len(bounded) == 4

    # Advancing clock past 15s TTL expires cached entries.
    now[0] += 16.0
    with pytest.raises(ak.AuroraKanbanError):
        cli.get_card("t_lru_0")
    assert len(calls) == 8


def test_session_tasks_for_panel_falls_back_per_session_when_open_board_page_is_full():
    """A full 500-card open-board page may be truncated: cards past it must still
    reach the panel through the per-session owning_session_id query."""
    calls: list[dict[str, Any]] = []
    filler = [
        {"id": f"t_fill_{i:03d}", "title": f"Filler {i}", "status": "running", "lane": "hermes", "owning_session_id": "other"}
        for i in range(500)
    ]
    hidden = {"id": "t_hidden", "title": "Past first page", "status": "running", "lane": "hermes", "owning_session_id": "sess-1"}

    class PagedKanbanClient(ak.AuroraKanbanClient):
        def __init__(self) -> None:
            super().__init__("http://127.0.0.1:8780")

        def _request(self, method: str, path: str, *, query=None, body=None):  # type: ignore[override]
            q = dict(query or {})
            calls.append(q)
            if method == "GET" and path == "/v1/cards":
                owner = q.get("owning_session_id")
                if owner == "sess-1":
                    return {"cards": [dict(hidden)]}
                if owner:
                    return {"cards": []}
                return {"cards": [dict(c) for c in filler]}
            return {}

    rows = ak.session_tasks_for_panel(["sess-0", "sess-1"], ["running"], client=PagedKanbanClient())
    assert [r["id"] for r in rows] == ["t_hidden"]
    assert {q.get("owning_session_id") for q in calls if q.get("owning_session_id")} == {"sess-0", "sess-1"}


def test_change_watcher_aurora_sig_read_failure_returns_cached_or_none(tmp_path, monkeypatch, _sessions_cp):
    """During an Aurora outage the watcher keeps the last good signature (no spurious
    sessions.changed); with nothing cached it reports None."""
    # change_watcher functions run rebound onto tui_gateway.server globals.
    change_watcher = tui_server
    _sessions_cp.sessions["s-1"] = _row("s-1", "default", title="Initial", at="2026-12-01T01:00:00+00:00")
    monkeypatch.setattr(change_watcher, "SESSION_DIGEST_MIN_S", 0.0)
    change_watcher._sessions_db_sig_cache.clear()
    change_watcher._sessions_digest_at.clear()
    db_path = tmp_path / "state.db"
    real_list = aurora_sessions.list_sessions
    down = [True]

    def _list(*args, **kwargs):
        if down[0]:
            raise RuntimeError("aurora down")
        return real_list(*args, **kwargs)

    monkeypatch.setattr(aurora_sessions, "list_sessions", _list)
    assert change_watcher._session_db_content_sig(db_path) is None

    down[0] = False
    sig = change_watcher._session_db_content_sig(db_path)
    assert sig is not None and sig[0] == "aurora"

    down[0] = True
    assert change_watcher._session_db_content_sig(db_path) == sig
