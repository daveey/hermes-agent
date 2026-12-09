"""Typed keyset decoder refusals before any dashboard error normalization."""
import threading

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


def test_display_snapshot_overlaps_independent_reads(monkeypatch):
    barrier = threading.Barrier(4, timeout=3)
    open_rows = [{"id": "open", "status": "ready"}]
    done_rows = [{"id": "done", "status": "done"}]
    lanes = [{"name": "hermes"}]

    class Client:
        def list_board_cards(self, *, include_terminal):
            assert include_terminal is False
            barrier.wait()
            return open_rows

        def list_board_done_cards(self, **kwargs):
            assert kwargs == {"done_limit": 80, "tenant": "hermes",
                              "workflow_template_id": "wf", "current_step_key": "step"}
            barrier.wait()
            return {"cards": done_rows, "total": 6000}

        def list_board_choices(self):
            barrier.wait()
            return {"tenants": ["archived-only"], "assignees": ["old-done-owner"]}

        def list_lanes(self):
            barrier.wait()
            return lanes

    monkeypatch.setattr(ak, "board_snapshot_cache_key", lambda **kw: ("fixture",))
    monkeypatch.setattr(ak, "AuroraKanbanClient", Client)
    assert ak.get_board_display_snapshot(
        tenant="hermes", workflow_template_id="wf", current_step_key="step",
    ) == {"cards": open_rows + done_rows, "done_total": 6000, "lanes": lanes,
          "tenants": ["archived-only"], "assignees": ["old-done-owner"]}


@pytest.mark.parametrize("failed", ["open", "done", "choices", "lanes"])
def test_display_snapshot_parallel_failure_has_no_partial_success(monkeypatch, failed):
    finished = set()
    lock = threading.Lock()

    def read(name, value):
        with lock:
            finished.add(name)
        if name == failed:
            raise ak.AuroraKanbanError(503, "fixture refused " + name)
        return value

    class Client:
        def list_board_cards(self, **kwargs):
            return read("open", [])

        def list_board_done_cards(self, **kwargs):
            return read("done", {"cards": [], "total": 0})

        def list_board_choices(self):
            return read("choices", {"tenants": [], "assignees": []})

        def list_lanes(self):
            return read("lanes", [])

    monkeypatch.setattr(ak, "board_snapshot_cache_key", lambda **kw: ("fixture",))
    monkeypatch.setattr(ak, "AuroraKanbanClient", Client)
    with pytest.raises(ak.AuroraKanbanError, match="fixture refused " + failed):
        ak.get_board_display_snapshot()
    # Executor teardown joins every submitted reader, even on remote refusal.
    assert finished == {"open", "done", "choices", "lanes"}
