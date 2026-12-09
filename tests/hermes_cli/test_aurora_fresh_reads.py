"""Aurora read caches are opt-in for display pollers only.

Fences (``_continue_refusal``), read-modify-write and CAS callers read through
the same ``get_card`` / ``get_session`` accessors, so outside ``poller_reads()``
every read must reach the control plane and observe other processes' writes.
"""

from __future__ import annotations

from typing import Any

import httpx
import pytest

from hermes_cli import aurora_kanban as ak
from hermes_cli import aurora_sessions
from hermes_cli.kanban_aurora_tools import _continue_refusal
from hermes_cli.aurora_read_cache import poller_reads


class _ExternalBoardClient(ak.AuroraKanbanClient):
    """Card store that another process mutates behind this process's back."""

    def __init__(self, cards: dict[str, dict[str, Any]]) -> None:
        super().__init__("http://127.0.0.1:8780")
        self.cards = cards
        self.gets = 0

    def _request(self, method: str, path: str, *, query=None, body=None):  # type: ignore[override]
        if method == "GET" and path.startswith("/v1/cards/"):
            self.gets += 1
            cid = path.split("/v1/cards/", 1)[1]
            if cid not in self.cards:
                raise ak.AuroraKanbanError(404, f"HTTP 404 GET {path}: card not found")
            return {"card": dict(self.cards[cid]), "runs": [], "comments": [], "dependencies": []}
        if method == "GET" and path == "/v1/cards":
            return {"cards": [dict(c) for c in self.cards.values()]}
        return {}


@pytest.fixture(autouse=True)
def _clean_caches():
    ak.invalidate_card_cache()
    aurora_sessions.invalidate_session_cache()
    yield
    ak.invalidate_card_cache()
    aurora_sessions.invalidate_session_cache()


def test_continue_fence_refuses_card_completed_by_another_process():
    cards: dict[str, dict[str, Any]] = {"t_x": {"id": "t_x", "status": "running", "current_run_id": "run-1"}}
    cli = _ExternalBoardClient(cards)
    assert _continue_refusal("t_x", "t_x", "run-1", cli) is None

    # Another process completes the card; no local write invalidates anything.
    cards["t_x"] = {"id": "t_x", "status": "done", "current_run_id": None}
    refusal = _continue_refusal("t_x", "t_x", "run-1", cli)
    assert refusal is not None and "status='done'" in refusal


def test_get_card_fresh_outside_poller_scope_and_cached_inside():
    cards = {"t_y": {"id": "t_y", "status": "ready", "title": "v1"}}
    cli = _ExternalBoardClient(cards)
    assert cli.get_card("t_y")["card"]["title"] == "v1"
    cards["t_y"]["title"] = "v2"
    assert cli.get_card("t_y")["card"]["title"] == "v2"
    assert cli.gets == 2

    with poller_reads():
        cli.get_card("t_y")
        cli.get_card("t_y")
    assert cli.gets == 3


def test_card_created_by_another_process_is_visible_without_negative_cache():
    cards: dict[str, dict[str, Any]] = {}
    cli = _ExternalBoardClient(cards)
    with pytest.raises(ak.AuroraKanbanError):
        cli.get_card("t_new")
    cards["t_new"] = {"id": "t_new", "status": "ready"}
    assert cli.get_card("t_new")["card"]["id"] == "t_new"


def test_poller_negative_cache_never_outlives_positive_ttl():
    assert ak.CARD_404_TTL_S <= ak._KANBAN_READ_CACHE_TTL_S


def test_list_cards_fresh_outside_poller_scope():
    cards = {"t_z": {"id": "t_z", "status": "ready"}}
    cli = _ExternalBoardClient(cards)
    assert [c["id"] for c in cli.list_cards()] == ["t_z"]
    cards["t_w"] = {"id": "t_w", "status": "ready"}
    assert sorted(c["id"] for c in cli.list_cards()) == ["t_w", "t_z"]


def test_get_session_cas_revision_fresh_outside_poller_scope(monkeypatch):
    state = {"runtime_revision": 1}
    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.path)
        row = {
            "id": "s-cas",
            "profile_name": "default",
            "source": "desktop",
            "title": "t",
            "started_at": "2026-12-01T00:00:00+00:00",
            "last_activity_at": "2026-12-01T00:00:00+00:00",
            "message_count": 0,
            "runtime_revision": state["runtime_revision"],
        }
        return httpx.Response(200, json={"session": row, "lineage_ids": ["s-cas"]})

    client = httpx.Client(base_url="http://127.0.0.1:8780", transport=httpx.MockTransport(handler))
    monkeypatch.setenv("HERMES_AURORA_PRIMARY", "1")
    aurora_sessions.set_http_client_for_tests(client)
    try:
        assert (aurora_sessions.get_session("s-cas") or {})["runtime_revision"] == 1
        state["runtime_revision"] = 2  # another gateway won the CAS
        assert (aurora_sessions.get_session("s-cas") or {})["runtime_revision"] == 2
        assert len(calls) == 2

        with poller_reads():
            aurora_sessions.get_session("s-cas")
            aurora_sessions.get_session("s-cas")
        assert len(calls) == 3
    finally:
        aurora_sessions.set_http_client_for_tests(None)
        client.close()


def test_poller_get_card_reuses_stamp_cache_and_refreshes_on_mutation():
    card = {
        "id": "t_stamp_1",
        "status": "scheduled",
        "version": 3,
        "updated_at": "2026-12-03T20:00:00+00:00",
        "comment_count": 1,
        "run_count": 1,
        "current_run_id": None,
        "last_heartbeat_at": None,
        "unmet_dependencies": 0,
    }
    cli = _ExternalBoardClient({"t_stamp_1": dict(card)})
    ak.invalidate_kanban_cache()

    with poller_reads():
        cli.list_cards(include_terminal=False, limit=500)
        d1 = cli.get_card("t_stamp_1")
        assert d1["card"]["version"] == 3
        assert cli.gets == 1

        # Simulate _CARD_DETAIL_CACHE 2.5s expiry while list_cards reports the same stamp.
        ak._CARD_DETAIL_CACHE.invalidate()
        ak._CARD_LIST_CACHE.invalidate()
        cli.list_cards(include_terminal=False, limit=500)
        d2 = cli.get_card("t_stamp_1")
        assert d2["card"]["version"] == 3
        assert cli.gets == 1  # stamp cache hit: zero extra GET /v1/cards/{id}

        # Mutation bumps version in list_cards -> immediate stamp miss -> fresh detail fetch.
        cli.cards["t_stamp_1"] = {**card, "version": 4, "updated_at": "2026-12-03T20:00:10+00:00"}
        ak._CARD_DETAIL_CACHE.invalidate()
        ak._CARD_LIST_CACHE.invalidate()
        cli.list_cards(include_terminal=False, limit=500)
        d3 = cli.get_card("t_stamp_1")
        assert d3["card"]["version"] == 4
        assert cli.gets == 2

    # Fresh read outside poller_reads() always bypasses the stamp cache.
    cli.get_card("t_stamp_1")
    assert cli.gets == 3


def test_multi_page_panel_reuses_details_despite_terminal_listing_pressure():
    cards = {
        f"t_display_{i}": {"id": f"t_display_{i}", "status": "blocked", "version": 1, "lane": "display"}
        for i in range(700)
    }
    cards.update({
        f"t_history_{i}": {"id": f"t_history_{i}", "status": "done", "version": 1, "lane": "history"}
        for i in range(1400)
    })

    class PagedClient(_ExternalBoardClient):
        def _request(self, method, path, *, query=None, body=None):
            if method == "GET" and path == "/v1/cards":
                assert query is not None
                rows = [dict(c) for c in self.cards.values() if c["lane"] == query["lane"]]
                start = query.get("offset", 0)
                return {"cards": rows[start:start + query["limit"]]}
            return super()._request(method, path, query=query, body=body)

    cli = PagedClient(cards)
    with poller_reads():
        for _ in range(2):
            # Revalidate lists after the ordinary detail/list TTLs expire.
            ak._CARD_DETAIL_CACHE.invalidate()
            ak._CARD_LIST_CACHE.invalidate()
            for offset in (0, 500):
                cli.list_cards(lane="display", limit=500, offset=offset)
            for offset in (0, 500, 1000):
                cli.list_cards(lane="history", include_terminal=True, limit=500, offset=offset)
            for i in range(700):
                assert cli.get_card(f"t_display_{i}")["card"]["version"] == 1
        assert cli.gets == 700, "unchanged multi-page boards must not cyclically refetch every detail"

        cards["t_display_0"]["version"] = 2
        ak._CARD_DETAIL_CACHE.invalidate()
        ak._CARD_LIST_CACHE.invalidate()
        cli.list_cards(lane="display", limit=500)
        assert cli.get_card("t_display_0")["card"]["version"] == 2
        assert cli.gets == 701

    cli.get_card("t_display_0")
    assert cli.gets == 702, "fresh lifecycle readers must remain uncached"
