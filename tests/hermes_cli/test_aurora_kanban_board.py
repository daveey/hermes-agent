"""Typed keyset decoder refusals before any dashboard error normalization."""
import pytest

from hermes_cli import aurora_kanban as ak


@pytest.mark.parametrize("payload", [
    {"cards": {}, "has_more": False, "next_cursor": None},
    {"cards": [], "has_more": 0, "next_cursor": None},
    {"cards": [], "has_more": False},
    {"cards": [None], "has_more": False, "next_cursor": None},
    {"cards": [{"id": 1}], "has_more": False, "next_cursor": None},
    {"cards": [{"id": ""}], "has_more": False, "next_cursor": None},
    {"cards": [], "has_more": True, "next_cursor": ""},
    {"cards": [{"id": "t_a"}], "has_more": True, "next_cursor": "t_b"},
    {"cards": [], "has_more": False, "next_cursor": "t_a"},
])
def test_page_refusal_is_typed(payload):
    with pytest.raises(ak.AuroraKanbanError) as error:
        ak._board_page(payload, None)
    assert error.value.status == 503


def test_terminal_and_continuation_decode():
    assert ak._board_page({"cards": [], "has_more": False, "next_cursor": None}, None) == ([], None)
    row = {"id": "t_b"}
    assert ak._board_page({"cards": [row], "has_more": True, "next_cursor": "t_b"}, "t_a") == ([row], "t_b")
    with pytest.raises(ak.AuroraKanbanError):
        ak._board_page({"cards": [row], "has_more": False, "next_cursor": None}, "t_b")


@pytest.mark.parametrize("patch", [
    {"cards": {}}, {"cards": [None]}, {"cards": [{"id": "t_a", "status": "archived"}]},
    {"total": None}, {"total": True}, {"total": -1}, {"total": 0}, {"has_more": 1},
    {"cards": [{"id": 1, "status": "done"}]},
    {"cards": [{"id": ["t_a"], "status": "done"}]},
    {"cards": [{"id": "t_a", "status": "done"}] * 2, "total": 2},
    {"cards": [], "total": 2500},
    {"has_more": True, "total": 2},
    {"next_cursor": "unexpected"},
])
def test_recent_done_refuses_malformed_metadata(monkeypatch, patch):
    client = ak.AuroraKanbanClient("http://127.0.0.1:1", api_token="fixture")
    payload = {"cards": [{"id": "t_a", "status": "done"}], "has_more": False, "total": 1, **patch}
    monkeypatch.setattr(client, "_request", lambda *a, **kw: payload)
    with pytest.raises(ak.AuroraKanbanError):
        client.list_board_done_cards(done_limit=80)


def test_recent_done_refuses_cross_page_duplicate(monkeypatch):
    client = ak.AuroraKanbanClient("http://127.0.0.1:1", api_token="fixture")
    payload = {"cards": [{"id": "t_a", "status": "done"}], "has_more": True,
               "total": 3, "next_cursor": "opaque-first"}
    monkeypatch.setattr(client, "_request", lambda *a, **kw: payload)
    with pytest.raises(ak.AuroraKanbanError, match="repeats card IDs"):
        client.list_board_done_cards(done_limit=3)


@pytest.mark.parametrize("second", [
    {"cards": [{"id": "t_b", "status": "done"}], "has_more": False, "total": 2},
    {"cards": [], "has_more": False, "total": 3},
    {"cards": [{"id": "t_b", "status": "done"}], "has_more": True, "total": 3},
])
def test_recent_done_refuses_inconsistent_continuation(monkeypatch, second):
    client = ak.AuroraKanbanClient("http://127.0.0.1:1", api_token="fixture")
    pages = iter([
        {"cards": [{"id": "t_a", "status": "done"}], "has_more": True,
         "total": 3, "next_cursor": "first"}, second,
    ])
    monkeypatch.setattr(client, "_request", lambda *a, **kw: next(pages))
    with pytest.raises(ak.AuroraKanbanError):
        client.list_board_done_cards(done_limit=2)


def test_recent_done_validates_cursor_even_at_requested_bound(monkeypatch):
    client = ak.AuroraKanbanClient("http://127.0.0.1:1", api_token="fixture")
    monkeypatch.setattr(client, "_request", lambda *a, **kw: {
        "cards": [{"id": "t_a", "status": "done"}], "has_more": True, "total": 2,
    })
    with pytest.raises(ak.AuroraKanbanError, match="continuation is malformed"):
        client.list_board_done_cards(done_limit=1)


@pytest.mark.parametrize("facets", [None, {}, {"effective_tenants": None},
                                    {"effective_tenants": "hermes"}, {"effective_tenants": [None]},
                                    {"effective_tenants": [""]}])
def test_board_choices_refuse_missing_or_malformed_facets(monkeypatch, facets):
    client = ak.AuroraKanbanClient("http://127.0.0.1:1", api_token="fixture")
    monkeypatch.setattr(client, "_request", lambda *a, **kw: {"facets": facets})
    with pytest.raises(ak.AuroraKanbanError, match="choices unavailable or malformed"):
        client.list_board_choices()
