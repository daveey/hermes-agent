"""Tests for AuroraKanbanClient list_workers poller cache and ETag/304 handling."""
from __future__ import annotations

import io
import urllib.error

from hermes_cli import aurora_kanban as ak
from hermes_cli.aurora_read_cache import poller_reads


def test_list_workers_poller_cache_and_etag_304(monkeypatch):
    ak.invalidate_kanban_cache()
    seen_inm: list[str | None] = []

    class _Resp:
        def __init__(self, body: bytes, etag: str):
            self._body = body
            self.headers = {"ETag": etag}

        def read(self):
            return self._body

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    def fake_urlopen(req, timeout=5.0):
        inm = req.headers.get("If-none-match") or req.headers.get("If-None-Match")
        seen_inm.append(inm)
        if inm == '"etag-workers-1"':
            raise urllib.error.HTTPError(req.full_url, 304, "Not Modified", {"ETag": '"etag-workers-1"'}, io.BytesIO(b""))
        return _Resp(b'{"workers":[{"worker_id":"w-a2","status":"online"}]}', '"etag-workers-1"')

    monkeypatch.setattr(ak.urllib.request, "urlopen", fake_urlopen)
    cli = ak.AuroraKanbanClient(base_url="http://127.0.0.1:19876", api_token="tok-test")

    # Poller reads coalesce inside TTL
    with poller_reads():
        w1 = cli.list_workers()
        w2 = cli.list_workers()
    assert w1 == [{"worker_id": "w-a2", "status": "online"}]
    assert w2 == w1
    assert len(seen_inm) == 1

    # Non-poller read sends If-None-Match and reuses cached payload on 304
    w3 = cli.list_workers()
    assert w3 == w1
    assert seen_inm == [None, '"etag-workers-1"']


def test_get_card_etag_304_and_selective_invalidation(monkeypatch):
    ak.invalidate_kanban_cache()
    seen_inm: list[tuple[str, str | None]] = []

    class _Resp:
        def __init__(self, body: bytes, etag: str):
            self._body = body
            self.headers = {"ETag": etag}

        def read(self):
            return self._body

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    def fake_urlopen(req, timeout=5.0):
        inm = req.headers.get("If-none-match") or req.headers.get("If-None-Match")
        path = req.selector
        seen_inm.append((path, inm))
        if path == "/v1/cards/t_a":
            if inm == '"etag-a-1"':
                raise urllib.error.HTTPError(req.full_url, 304, "Not Modified", {"ETag": '"etag-a-1"'}, io.BytesIO(b""))
            return _Resp(b'{"card":{"id":"t_a","status":"ready","version":1},"runs":[],"comments":[]}', '"etag-a-1"')
        if path == "/v1/cards/t_b":
            if inm == '"etag-b-1"':
                raise urllib.error.HTTPError(req.full_url, 304, "Not Modified", {"ETag": '"etag-b-1"'}, io.BytesIO(b""))
            return _Resp(b'{"card":{"id":"t_b","status":"ready","version":1},"runs":[],"comments":[]}', '"etag-b-1"')
        raise AssertionError(f"unexpected path: {path}")

    monkeypatch.setattr(ak.urllib.request, "urlopen", fake_urlopen)
    cli = ak.AuroraKanbanClient(base_url="http://127.0.0.1:19876", api_token="tok-test")

    a1 = cli.get_card("t_a")
    b1 = cli.get_card("t_b")
    assert a1["card"]["id"] == "t_a"
    assert b1["card"]["id"] == "t_b"

    # Re-fetch both -> both send If-None-Match and get 304 reuse
    a2 = cli.get_card("t_a")
    b2 = cli.get_card("t_b")
    assert a2 == a1 and b2 == b1

    # Invalidating t_a evicts t_a ETag but preserves t_b ETag
    ak.invalidate_kanban_cache("t_a")
    cli.get_card("t_a")
    cli.get_card("t_b")
    assert seen_inm == [
        ("/v1/cards/t_a", None),
        ("/v1/cards/t_b", None),
        ("/v1/cards/t_a", '"etag-a-1"'),
        ("/v1/cards/t_b", '"etag-b-1"'),
        ("/v1/cards/t_a", None),
        ("/v1/cards/t_b", '"etag-b-1"'),
    ]


def test_is_etag_path_filtering():
    assert ak._is_etag_path("/v1/cards")
    assert ak._is_etag_path("/v1/workers")
    assert ak._is_etag_path("/v1/cards/t_01a194b9de51e620")
    assert not ak._is_etag_path("/v1/cards/wait-history")
    assert not ak._is_etag_path("/v1/cards/throughput")
    assert not ak._is_etag_path("/v1/cards/t_01a194b9de51e620/attachments")
    assert not ak._is_etag_path("/v1/cards/")


def test_panel_link_404_cache_avoids_repeat_lookups(monkeypatch):
    from hermes_cli import aurora_kanban_panel as panel

    ak.invalidate_kanban_cache()
    calls: list[str] = []

    class _StubClient(ak.AuroraKanbanClient):
        def __init__(self):
            super().__init__(base_url="http://127.0.0.1:19876", api_token="tok-test")

        def get_card(self, card_id: str):
            calls.append(card_id)
            if card_id == "t_parent":
                return {
                    "card": {
                        "id": "t_parent",
                        "title": "parent",
                        "status": "scheduled",
                        "lane": "default",
                        "metadata": {"wake_on_card": {"card_id": "t_missing_link"}},
                    },
                    "dependencies": [],
                    "runs": [],
                    "comments": [],
                }
            raise ak.AuroraKanbanError(404, "not found")

        def _request(self, method, path, *, query=None, body=None):
            assert (method, path) == ("GET", "/v1/cards")
            assert query["ids"] == "t_missing_link"
            calls.append("t_missing_link")
            return {"cards": [], "has_more": False}

    monkeypatch.setattr(ak, "_resolve_gateway_profile", lambda: ("gw-test", "default"))
    cli = _StubClient()

    r1 = panel.session_card_detail_for_panel("t_parent", client=cli)
    assert r1 is not None
    assert calls == ["t_parent", "t_missing_link"]

    # Second call skips t_missing_link via _PANEL_LINK_404_CACHE
    r2 = panel.session_card_detail_for_panel("t_parent", client=cli)
    assert r2 is not None
    assert calls == ["t_parent", "t_missing_link", "t_parent"]

    # Explicit invalidation clears the panel link 404 cache
    ak.invalidate_kanban_cache("t_missing_link")
    r3 = panel.session_card_detail_for_panel("t_parent", client=cli)
    assert r3 is not None
    assert calls == ["t_parent", "t_missing_link", "t_parent", "t_parent", "t_missing_link"]
