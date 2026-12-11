"""CP full pages can be shorter than a caller's requested collection."""
from __future__ import annotations

import copy

import pytest

from hermes_cli import aurora_kanban as ak
from hermes_cli.aurora_read_cache import poller_reads


class CappedClient(ak.AuroraKanbanClient):
    def __init__(self, *, include_cursor: bool = False):
        super().__init__("http://127.0.0.1:9")
        self.include_cursor = include_cursor
        self.rows = [{"id": f"t_{i:03}", "version": 1, "status": "blocked", "body": "retained"}
                     for i in range(125)]
        self.queries = []
        self.details = 0

    def _request(self, method, path, *, query=None, body=None, **credentials):
        if path.startswith("/v1/cards/"):
            self.details += 1
            card = next(c for c in self.rows if c["id"] == path.rsplit("/", 1)[1])
            return {"card": copy.deepcopy(card), "runs": [], "comments": []}
        assert query is not None
        self.queries.append(dict(query))
        start = int(query.get("after", query.get("offset", 0)))
        end = min(start + min(50, query["limit"]), len(self.rows))
        payload = {"cards": copy.deepcopy(self.rows[start:end]), "has_more": end < len(self.rows)}
        if self.include_cursor:
            payload["next_cursor"] = str(end) if end < len(self.rows) else None
        return payload


@pytest.fixture(autouse=True)
def caches():
    ak.invalidate_card_cache()
    yield
    ak.invalidate_card_cache()


def test_capped_pages_preserve_full_rows_and_all_list_stamps():
    cli = CappedClient()
    with poller_reads():
        rows = cli.list_cards(limit=200)
        assert rows == cli.rows
        assert [q["limit"] for q in cli.queries] == [200, 150, 100]
        assert [q.get("offset") for q in cli.queries] == [None, 50, 100]
        for c in rows:
            cli.get_card(c["id"])
        ak._CARD_DETAIL_CACHE.invalidate()
        ak._CARD_LIST_CACHE.invalidate()
        assert cli.list_cards(limit=200) == cli.rows
        for c in rows:
            cli.get_card(c["id"])
        assert cli.details == 125
    cli.get_card("t_124")
    assert cli.details == 126, "lifecycle readers bypass display caches"


def test_default_order_offset_pagination_advances_from_initial_offset():
    cli = CappedClient(include_cursor=False)
    assert cli.list_cards(limit=60, offset=10) == cli.rows[10:70]
    assert cli.queries == [
        {"status": None, "lane": None, "owning_session_id": None, "include_terminal": False,
         "limit": 60, "offset": 10},
        {"status": None, "lane": None, "owning_session_id": None, "include_terminal": False,
         "limit": 10, "offset": 60},
    ]


def test_default_order_offset_pagination_deduplicates_shifted_boundary_rows():
    cli = CappedClient(include_cursor=False)
    replies = iter([
        {"cards": [{"id": "t_001"}, {"id": "t_002"}], "has_more": True},
        {"cards": [{"id": "t_002"}, {"id": "t_003"}], "has_more": False},
    ])
    cli._request = lambda *a, **kw: next(replies)
    assert [c["id"] for c in cli.list_cards(limit=10)] == ["t_001", "t_002", "t_003"]


def test_cursor_mode_offset_applies_only_to_first_page_and_requested_limit_is_retained():
    cli = CappedClient(include_cursor=True)
    assert cli.list_cards(limit=60, offset=10) == cli.rows[10:70]
    assert cli.queries == [
        {"status": None, "lane": None, "owning_session_id": None, "include_terminal": False,
         "limit": 60, "offset": 10},
        {"status": None, "lane": None, "owning_session_id": None, "include_terminal": False,
         "limit": 10, "after": "60"},
    ]


@pytest.mark.parametrize("payloads", [
    [{"cards": [], "has_more": True}],
    [{"cards": [{"id": "a"}], "has_more": True, "next_cursor": None}],
    [{"cards": [], "has_more": True, "next_cursor": "x"}],
    [{"cards": [{"id": "a"}], "has_more": True, "next_cursor": 7}],
    [{"cards": [{"id": "a"}], "has_more": True, "next_cursor": ""}],
    [{"cards": [{"id": "a"}], "has_more": True, "next_cursor": "x"},
     {"cards": [{"id": "b"}], "has_more": True, "next_cursor": "x"}],
    [{"cards": [{"id": "a"}], "has_more": True, "next_cursor": "x"},
     {"cards": [{"id": "b"}], "has_more": True}],
    [{"cards": [{"id": "a"}], "has_more": True, "next_cursor": "x"},
     {"cards": [{"id": "a"}], "has_more": False}],
    [{"cards": [{"id": "a"}, {"id": "a"}]}],
    [{"cards": [{"title": "missing id"}]}],
    [{"cards": [None]}],
    [{"cards": [{"id": str(i)} for i in range(501)]}],
])
def test_malformed_continuations_fail_without_caching_partial_inventory(payloads):
    cli = CappedClient()
    replies = iter(payloads)
    cli._request = lambda *a, **kw: next(replies)
    with poller_reads(), pytest.raises(ak.AuroraKanbanError):
        cli.list_cards(limit=500)
    hit, _ = ak._CARD_STAMP_CACHE.get((cli._cache_scope(), "a"))
    assert not hit
