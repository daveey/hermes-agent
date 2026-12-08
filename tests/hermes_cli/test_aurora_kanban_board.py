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
