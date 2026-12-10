"""Panel summary hydration stays bounded without substituting summaries for detail."""
from datetime import datetime

import pytest

from hermes_cli import aurora_kanban as ak
from hermes_cli import aurora_kanban_panel as panel


class BatchClient(ak.AuroraKanbanClient):
    def __init__(self, cards):
        super().__init__(base_url="http://127.0.0.1:19876", api_token="test")
        self.cards = {c["id"]: c for c in cards}
        self.queries = []
        self.details = []

    def _request(self, method, path, *, query=None, body=None):
        assert (method, path) == ("GET", "/v1/cards")
        self.queries.append(query)
        assert query["view"] == "summary"
        assert query["include_terminal"] is True
        ids = query["ids"].split(",")
        assert len(ids) <= 100
        return {"cards": [self.cards[i] for i in reversed(ids) if i in self.cards], "has_more": False}

    def get_card(self, cid):
        self.details.append(cid)
        assert cid == "selected", "linked summaries must not issue per-card detail reads"
        return {"card": self.cards[cid], "dependencies": list(self.cards)[1:],
                "runs": [], "comments": [{"id": 1, "body": "fresh steering"}]}


def test_panel_batches_missing_parents_and_preserves_unknowns():
    parents = [{"id": f"p{i}", "title": f"Parent {i}", "status": "running"} for i in range(101)]
    client = BatchClient(parents + [{"id": "done", "status": "done"}])
    raw = {f"c{i}": {"unmet_dependency_ids": [f"p{i}"]} for i in range(101)}
    raw.update({"duplicate": {"unmet_dependency_ids": ["p0"]},
                "missing": {"unmet_dependency_ids": ["gone"]},
                "terminal": {"unmet_dependency_ids": ["done", "p0"]},
                "empty": {"unmet_dependency_ids": []}})
    rows = [{"id": cid, "board": "default", "status": "ready", "unmet_dependencies": 1} for cid in raw]
    panel._hydrate_panel_upstream(rows, raw, cli=client, gw="gw", prof="default")
    assert len(client.queries) == 2
    requested = [i for q in client.queries for i in q["ids"].split(",")]
    assert len(requested) == len(set(requested)) == 103
    assert client.details == []
    assert rows[0]["upstream"]["title"] == "Parent 0"
    assert rows[0]["status"] == "todo"
    by_id = {r["id"]: r for r in rows}
    assert by_id["missing"]["upstream"]["status"] == "unknown"
    assert by_id["terminal"]["upstream"]["id"] == "p0"
    assert "upstream" not in by_id["empty"]


def test_older_summary_does_not_fan_out_to_details():
    client = BatchClient([])
    rows = [{"id": f"c{i}", "status": "ready", "unmet_dependencies": 1} for i in range(4)]
    panel._hydrate_panel_upstream(rows, {}, cli=client, gw="gw", prof="default")
    assert client.details == []
    assert client.queries == []


def test_failed_batch_does_not_negative_cache_missing_ids(monkeypatch):
    monkeypatch.setattr(ak, "poller_reads_active", lambda: True)
    client = BatchClient([])
    client._request = lambda *a, **kw: {"cards": [], "next_cursor": "truncated"}
    assert panel._panel_link_summaries(client, ["a"]) == {}
    assert not ak._PANEL_LINK_404_CACHE.get((client._cache_scope(), "a"))[0]
    client._request = lambda *a, **kw: {"cards": [{"id": "a"}], "has_more": False}
    assert panel._panel_link_summaries(client, ["a"]) == {"a": {"id": "a"}}


def test_selected_detail_keeps_comments_but_batches_first_eight_links(monkeypatch):
    monkeypatch.setattr(ak, "_resolve_gateway_profile", lambda: ("gw", "default"))
    cards = [{"id": "selected", "status": "scheduled", "lane": "default"}] + [
        {"id": f"p{i}", "title": f"Link {i}", "status": "running", "lane": "default",
         "current_run_id": f"run{i}", "current_run_started_at": "2026-12-10T12:00:00Z",
         "last_heartbeat_at": "2026-12-10T12:01:00Z", "metadata": {}} for i in range(10)]
    client = BatchClient(cards)
    result = panel.session_card_detail_for_panel("selected", client=client)
    assert client.details == ["selected"]
    assert len(client.queries) == 1
    links = result["detail"]["link_tasks"]
    assert [c["id"] for c in links] == [f"p{i}" for i in range(8)]
    assert links[0]["current_run_id"] == "run0"
    assert links[0]["current_run_started_at"] == int(datetime.fromisoformat("2026-12-10T12:00:00+00:00").timestamp())
    assert result["detail"]["comments"][0]["body"] == "fresh steering"


@pytest.mark.parametrize("payload", [
    {"cards": [{"id": "unrequested"}], "has_more": False},
    {"cards": [], "has_more": True}, {"cards": [], "next_cursor": "truncated"},
    {"cards": [], "has_more": False, "next_cursor": "truncated"},
    {"cards": None, "has_more": False},
    {"cards": [{"id": "a"}, {"id": "a"}], "has_more": False},
])
def test_batch_rejects_ignored_filters_or_malformed_pages(payload):
    client = BatchClient([])
    client._request = lambda *a, **kw: payload
    with pytest.raises(ak.AuroraKanbanError):
        client.get_cards_summary(["a"])
    assert client.get_cards_summary([]) == {}
