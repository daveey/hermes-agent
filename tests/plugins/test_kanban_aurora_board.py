"""Public board reads over real loopback HTTP, without a retired SQLite open.

The HTTP fixture implements CP PR #470's live id_asc/after wire contract. It
is deliberately not evidence of a cross-request snapshot or a deployed CP.
"""
from __future__ import annotations

import copy
import importlib.util
import json
import os
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
import sys
from threading import Event, Thread
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit

from fastapi import FastAPI
from fastapi.testclient import TestClient
import pytest

from hermes_cli import aurora_kanban as ak
from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_connect as kbc


URL = "/api/plugins/kanban/board"


def card(ident, **fields):
    return {"id": ident, "title": ident, "status": "ready", "lane": "hermes",
            "priority": 0, "created_at": "2026-01-01T00:00:00Z", **fields}


@pytest.fixture
def board_env(tmp_path, monkeypatch):
    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setenv("HERMES_AURORA_KANBAN", "1")
    monkeypatch.setenv("HERMES_AURORA_PRIMARY", "0")
    monkeypatch.delenv("HERMES_KANBAN_DB", raising=False)
    monkeypatch.delenv("HERMES_KANBAN_BOARD", raising=False)
    ak.invalidate_kanban_cache()
    path = Path(__file__).resolve().parents[2] / "plugins/kanban/dashboard/plugin_api.py"
    spec = importlib.util.spec_from_file_location("kanban_board_loopback_test", path)
    assert spec is not None and spec.loader is not None
    plugin = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, spec.name, plugin)
    spec.loader.exec_module(plugin)
    app = FastAPI()
    app.include_router(plugin.router, prefix="/api/plugins/kanban")
    with TestClient(app) as client:
        yield client, home


@pytest.fixture
def cp_http(monkeypatch):
    state = SimpleNamespace(cards=[], calls=[], response=None, after_page=None, status=200)

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            parsed = urlsplit(self.path)
            query = parse_qs(parsed.query, keep_blank_values=True)
            state.calls.append((parsed.path, query))
            if parsed.path == "/v1/lanes":
                payload = {"lanes": [{"name": "hermes"}]}
            else:
                assert parsed.path == "/v1/cards"
                if state.response is not None:
                    payload = state.response(query)
                else:
                    start = 0
                    rows = sorted(state.cards, key=lambda row: row["id"])
                    status = query.get("status", [None])[0]
                    if status:
                        rows = [row for row in rows if row["status"] == status]
                    elif query.get("include_terminal") != ["true"]:
                        rows = [row for row in rows if row["status"] not in ("done", "archived", "cancelled")]
                    for name in ("tenant", "effective_tenant", "workflow_template_id", "current_step_key"):
                        if name in query:
                            rows = [row for row in rows if (
                                (row.get("tenant") or row.get("lane") or "default") if name == "effective_tenant"
                                else row.get(name, row.get("metadata", {}).get(name))
                            ) == query[name][0]]
                    total = len(rows)
                    facets = {}
                    for name in query.get("include_facets", [""])[0].split(","):
                        if name == "effective_tenants":
                            facets[name] = sorted({r.get("tenant") or r.get("lane") or "default" for r in rows})
                        elif name == "assignees":
                            facets[name] = sorted({r["assignee"] for r in rows if r.get("assignee")})
                    if query.get("order") == ["id_asc"]:
                        after = query.get("after", [""])[0]
                        rows = [row for row in rows if row["id"] > after]
                    elif query.get("order") == ["completed_desc"]:
                        rows.sort(key=lambda r: r["id"], reverse=True)
                        rows.sort(key=lambda r: (r.get("completed_at") is not None, r.get("completed_at") or ""), reverse=True)
                        start = int(query.get("after", ["cursor=0+/=="])[0].split("=")[1].split("+")[0])
                        rows = rows[start:]
                    else:
                        rows = rows[int(query.get("offset", [0])[0]):]
                    limit = min(500, int(query.get("limit", [500])[0]))
                    page = copy.deepcopy(rows[:limit])
                    more = len(rows) > limit
                    payload = {"cards": page, "has_more": more, "next_cursor": page[-1]["id"] if more else None}
                    if facets:
                        payload["facets"] = facets
                    if query.get("order") == ["completed_desc"] and more:
                        payload["next_cursor"] = f"cursor={start + limit}+/=="
                    if query.get("include_total") == ["true"]:
                        payload["total"] = total
                    if state.after_page is not None:
                        state.after_page(state, query)
            data = json.dumps(payload).encode()
            self.send_response(state.status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def log_message(self, *_args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    server.daemon_threads = False
    thread = Thread(target=server.serve_forever)
    thread.start()
    client_type = ak.AuroraKanbanClient
    monkeypatch.setattr(ak, "AuroraKanbanClient", lambda: client_type(
        f"http://127.0.0.1:{server.server_port}", api_token="fixture", timeout_s=2))
    try:
        yield state
    finally:
        server.shutdown()
        server.server_close()
        thread.join(5)
        assert not thread.is_alive()
        ak.invalidate_kanban_cache()


@pytest.fixture
def no_sqlite(monkeypatch):
    def refuse(*_args, **_kwargs):
        raise AssertionError("Aurora board attempted retired SQLite")
    monkeypatch.setattr(kbc, "connect", refuse)


def columns(response):
    assert response.status_code == 200, response.text
    return {col["name"]: col["tasks"] for col in response.json()["columns"]}


@pytest.mark.parametrize("status,count", [("ready", 1001), ("done", 501), ("archived", 501), ("cancelled", 501)])
def test_complete_terminal_and_open_inventory(board_env, cp_http, no_sqlite, status, count):
    client, home = board_env
    cp_http.cards = [card(f"t_{i:04d}", status=status) for i in range(count)]
    response = client.get(URL, params={"include_archived": "true", "done_limit": 0})
    out = columns(response)
    bucket = "archived" if status == "cancelled" else status
    assert len(out[bucket]) == count
    assert {row["id"] for row in out[bucket]} == {row["id"] for row in cp_http.cards}
    assert response.json()["source"] == "aurora"
    assert response.json()["latest_event_id"] == 0  # never a SQLite/CP feed cursor
    assert not (home / "kanban.db").exists()
    requests = [query for path, query in cp_http.calls if path == "/v1/cards"]
    assert all(q["order"] == ["id_asc"] and q["include_terminal"] == ["true"] for q in requests)
    assert all("offset" not in q and "status" not in q for q in requests)


@pytest.mark.parametrize("limit,expected", [(None, 80), (1, 1), (100, 100), (0, 501)])
def test_done_limit_is_explicit_and_applies_after_filters(board_env, cp_http, no_sqlite, limit, expected):
    client, _ = board_env
    cp_http.cards = [
        card(f"t_{i:04d}", status="done", completed_at=f"2026-01-01T00:{i // 60:02d}:{i % 60:02d}Z",
             body="history " * 600, metadata={"workflow_template_id": "wanted"})
        for i in range(501)
    ] + [card("t_newest_other", status="done", completed_at="2026-12-08T00:00:00Z"),
         card("t_ready", priority=100)]
    params = {"workflow_template_id": "wanted"}
    if limit is not None:
        params["done_limit"] = limit
    response = client.get(URL, params=params)
    out = columns(response)
    assert [row["id"] for row in out["done"]] == [f"t_{i:04d}" for i in reversed(range(501))][:expected]
    payload = response.json()
    assert payload["done_total"] == 501
    assert payload["done_truncated"] is (expected < 501)
    done = next(col for col in payload["columns"] if col["name"] == "done")
    assert (done["total"], done["omitted"]) == (501, 501 - expected)
    assert len([p for p, _ in cp_http.calls if p == "/v1/cards"]) == (2 if limit == 0 else 4)
    if limit is None:
        assert len(response.content) < 2 * 1024 * 1024
    # Sequential requests must not reuse a bounded result for full history (or vice versa).
    other = columns(client.get(URL, params={"done_limit": 0 if limit != 0 else 1}))
    assert len(other["done"]) == (502 if limit != 0 else 1)
    assert [row["id"] for row in other["ready"]] == ["t_ready"]


@pytest.mark.parametrize("limit", ["-1", "1.5", "nope"])
def test_invalid_done_limit_refuses_before_remote_read(board_env, cp_http, no_sqlite, limit):
    client, _ = board_env
    assert client.get(URL, params={"done_limit": limit}).status_code == 422
    assert cp_http.calls == []


def test_default_board_omits_detail_metadata_not_cards(board_env, cp_http, no_sqlite):
    client, _ = board_env
    # Continuation/handoff evidence grows independently of the visible card.
    metadata = {"continuation": {"checkpoint": "x" * 4096},
                "workflow_template_id": "ship", "current_step_key": "build"}
    cp_http.cards = [card(f"open_{i:04d}", metadata=metadata) for i in range(650)] + [
        card(f"done_{i:04d}", status="done", metadata=metadata) for i in range(100)]
    response = client.get(URL, params={"workflow_template_id": "ship", "current_step_key": "build"})
    out = columns(response)
    assert len(out["ready"]) == 650
    assert len(out["done"]) == 80
    assert response.json()["done_total"] == 100
    assert response.json()["source"] == "aurora"
    assert len(response.content) < 2 * 1024 * 1024
    assert all(row["metadata"] == {"workflow_template_id": "ship", "current_step_key": "build"} and row["metadata_omitted"] is True
               for row in out["ready"] + out["done"])
    # Unlimited history is still a preview; source records remain lossless.
    full = columns(client.get(URL, params={"done_limit": 0}))
    assert len(full["done"]) == 100
    assert full["ready"][0]["metadata"] == {"workflow_template_id": "ship", "current_step_key": "build"}
    assert full["ready"][0]["metadata_omitted"] is True
    assert cp_http.cards[0]["metadata"] == metadata


def test_board_attention_previews_bound_detail_evidence(board_env, cp_http, no_sqlite):
    client, _ = board_env
    evidence = "evidence " * 2048
    cp_http.cards = [card(
        f"blocked_{i:04d}", status="blocked", red=True, block_kind="human",
        blocking_question=evidence,
        blocking_choices=[{"id": "release", "label": "Release", "consequence": evidence}],
        holds=[{"id": "hold", "kind": "human", "situation": evidence}],
        waits=[{"kind": "timer", "note": evidence}],
        admission_hold={"summary": evidence, "evidence": evidence},
        result=evidence,
    ) for i in range(650)]
    response = client.get(URL)
    rows = columns(response)["blocked"]
    assert len(rows) == 650
    assert len(response.content) < 1024 * 1024
    for row in rows:
        assert row["needs_you"] is True
        assert row["red"] is True
        assert row["human_request"]["question"] == evidence[:240]
        assert row["human_request"]["choices"] == [{"id": "release", "label": "Release"}]
        assert row["latest_summary"] == evidence[:200]
        assert row["queue_reason"] == evidence[:240]
        assert row["holds"] == [{"id": "hold", "kind": "human"}]
        assert row["waits"] == [{"kind": "timer"}]
        assert "admission_hold" not in row
    assert cp_http.cards[0]["holds"][0]["situation"] == evidence
    assert cp_http.cards[0]["blocking_choices"][0]["consequence"] == evidence


@pytest.mark.parametrize("limit", [80, 650])
def test_default_queries_bound_terminal_history(board_env, cp_http, no_sqlite, limit):
    client, _ = board_env
    cp_http.cards = [card(f"open_{i:04d}") for i in range(1001)] + [
        card(f"done_{i:04d}", status="done", completed_at="2026-01-01T00:00:00Z") for i in range(2500)
    ] + [card(f"archived_{i:04d}", status="archived") for i in range(2500)]
    response = client.get(URL, params={"done_limit": limit})
    out = columns(response)
    assert len(out["ready"]) == 1001
    assert [r["id"] for r in out["done"]] == [f"done_{i:04d}" for i in reversed(range(2500))][:limit]
    assert response.json()["done_total"] == 2500
    assert response.json()["done_truncated"] is True
    queries = [q for p, q in cp_http.calls if p == "/v1/cards"]
    assert len(queries) == 5 + (limit + 499) // 500
    open_queries = [q for q in queries if q.get("order") == ["id_asc"]]
    assert len(open_queries) == 3
    assert all(q["include_terminal"] == ["false"] for q in open_queries)
    assert [q.get("after") for q in open_queries] == [None, ["open_0499"], ["open_0999"]]
    done_queries = [q for q in queries if q.get("order") == ["completed_desc"]]
    assert all(q["status"] == ["done"] and q["order"] == ["completed_desc"]
               and q["include_total"] == ["true"] for q in done_queries)
    assert sum(int(q["limit"][0]) for q in done_queries) == limit
    if limit > 500:
        assert done_queries[1]["after"] == ["cursor=500+/=="]


def test_done_filter_cache_and_zero_total(board_env, cp_http, no_sqlite):
    client, _ = board_env
    cp_http.cards = [card("done_wanted", status="done", tenant="wanted",
                          metadata={"workflow_template_id": "wf", "current_step_key": "step"})]
    params = {"tenant": "wanted", "workflow_template_id": "wf", "current_step_key": "step", "done_limit": 1}
    assert columns(client.get(URL, params=params))["done"][0]["id"] == "done_wanted"
    response = client.get(URL, params={**params, "current_step_key": "other"})
    assert columns(response)["done"] == []
    assert response.json()["done_total"] == 0
    assert response.json()["done_truncated"] is False
    queries = [q for p, q in cp_http.calls if p == "/v1/cards" and q.get("include_total") == ["true"]]
    assert len(queries) == 2
    assert queries[0]["effective_tenant"] == ["wanted"]
    assert "tenant" not in queries[0]
    assert queries[0]["workflow_template_id"] == ["wf"]
    assert queries[0]["current_step_key"] == ["step"]


@pytest.mark.parametrize("limit", [None, 0, 1])
def test_disabled_board_history_refuses_local_backend(board_env, cp_http, no_sqlite, monkeypatch, limit):
    client, home = board_env
    monkeypatch.setenv("HERMES_AURORA_KANBAN", "0")
    retained = home / "kanban.db"
    retained.write_bytes(b"retained history")
    response = client.get(URL, params={} if limit is None else {"done_limit": limit})
    assert response.status_code == 503
    assert cp_http.calls == []
    assert retained.read_bytes() == b"retained history"


def test_delete_boundary_and_mutable_status_priority_do_not_skip_tail(board_env, cp_http, no_sqlite):
    client, _ = board_env
    cp_http.cards = [card(f"t_{i:04d}") for i in range(1001)]

    def mutate(state, query):
        if query.get("order") == ["id_asc"] and "after" not in query:
            state.cards = [row for row in state.cards if row["id"] != "t_0499"]
            state.cards[0]["status"] = "done"
            state.cards[-1].update(priority=100, updated_at="2026-12-08T00:00:00Z")
    cp_http.after_page = mutate
    out = columns(client.get(URL))
    ids = [row["id"] for rows in out.values() for row in rows]
    assert len(ids) == 1001  # first page retained; all continuously present survivors included
    assert len(set(ids)) == 1001
    assert out["ready"][0]["id"] == "t_1000"
    assert [q["after"] for p, q in cp_http.calls if p == "/v1/cards" and "after" in q] == [["t_0499"], ["t_0999"]]


@pytest.mark.parametrize("count", [0, 1, 500, 1000])
def test_empty_and_exact_page_boundaries(board_env, cp_http, no_sqlite, count):
    client, _ = board_env
    cp_http.cards = [card(f"t_{i:04d}") for i in range(count)]
    out = columns(client.get(URL))
    assert sum(map(len, out.values())) == count
    assert len([p for p, _ in cp_http.calls if p == "/v1/cards"]) == max(1, (count + 499) // 500) + 3


def test_translation_filters_sort_and_global_choices(board_env, cp_http, no_sqlite):
    client, home = board_env
    (home / "profiles" / "idle").mkdir(parents=True)
    (home / "profiles" / "idle" / "config.yaml").write_text("{}")
    meta = {"workflow_template_id": "wf", "current_step_key": "build"}
    cp_http.cards = [
        card("t_z", priority=2, metadata=meta, assignee="builder"),
        card("t_a", priority=3, metadata=meta),
        card("t_b", priority=3, metadata=meta, created_at="2025-01-01T00:00:00Z"),
        card("t_done_old", status="done", completed_at="2025-01-01T00:00:00Z", metadata=meta),
        card("t_done_new", status="done", completed_at="2026-01-01T00:00:00Z", metadata=meta),
        card("t_done_null", status="done", metadata=meta),
        card("t_no_meta", tenant="other", assignee="other"),
        card("t_empty", metadata={"workflow_template_id": "", "current_step_key": ""}),
        card("t_wrong_wf", metadata={"workflow_template_id": "wf", "current_step_key": ""}),
        card("t_wrong_step", metadata={"workflow_template_id": "", "current_step_key": "build"}),
        card("t_cancelled", status="cancelled", metadata=meta),
    ]
    response = client.get(URL, params={"workflow_template_id": "wf", "current_step_key": "build"})
    out = columns(response)
    assert [row["id"] for row in out["ready"]] == ["t_b", "t_a", "t_z"]
    assert [row["id"] for row in out["done"]] == ["t_done_new", "t_done_old", "t_done_null"]
    assert response.json()["tenants"] == ["hermes", "other"]
    assert {"builder", "other", "idle"} <= set(response.json()["assignees"])
    empty = columns(client.get(URL, params={"workflow_template_id": "", "current_step_key": ""}))
    assert [row["id"] for row in empty["ready"]] == ["t_empty"]
    tenant = columns(client.get(URL, params={"tenant": "other"}))
    assert [row["id"] for row in tenant["ready"]] == ["t_no_meta"]
    archived = columns(client.get(URL, params={"include_archived": "true"}))["archived"]
    assert archived[0]["id"] == "t_cancelled"
    assert archived[0]["status"] == "archived"
    assert archived[0]["aurora_status"] == "cancelled"


@pytest.mark.parametrize("tenant", [None, "hermes", "default", ""])
def test_bounded_history_choices_and_effective_tenant_match_full_history(board_env, cp_http, no_sqlite, monkeypatch, tenant):
    client, home = board_env
    # Compare response semantics, not the wall time between the two requests.
    monkeypatch.setattr(sys.modules["kanban_board_loopback_test"]._aurora, "time",
                        SimpleNamespace(time=lambda: 1796083200))
    (home / "profiles" / "idle").mkdir(parents=True)
    (home / "profiles" / "idle" / "config.yaml").write_text("{}")
    cp_http.cards = [
        card("open", tenant="open", assignee="active"),
        card("recent", status="done", tenant="hermes", completed_at="2026-12-01T00:00:00Z"),
        card("fallback", status="done", tenant=None, completed_at="2026-11-01T00:00:00Z", assignee="old-builder"),
        card("old", status="done", tenant="old-only", assignee="old-reviewer"),
        card("default", status="done", tenant="", lane="", assignee="default-builder"),
        card("archived", status="archived", tenant=None, lane="archive-only", assignee="archive-only"),
        card("cancelled", status="cancelled", tenant="cancel-only", assignee="cancel-only"),
    ]
    params = {} if tenant is None else {"tenant": tenant}
    full = client.get(URL, params={**params, "done_limit": 0})
    bounded = client.get(URL, params={**params, "done_limit": 1})
    full_columns, bounded_columns = columns(full), columns(bounded)
    assert bounded.json()["tenants"] == full.json()["tenants"]
    assert bounded.json()["assignees"] == full.json()["assignees"]
    assert bounded.json()["done_total"] == full.json()["done_total"]
    assert bounded_columns["done"] == full_columns["done"][:1]
    assert bounded_columns["ready"] == full_columns["ready"]
    assert "archive-only" not in bounded.json()["assignees"]
    assert "cancel-only" not in bounded.json()["assignees"]


@pytest.mark.parametrize("reply", [
    {}, {"cards": [], "has_more": False},
    {"cards": {}, "has_more": False, "next_cursor": None},
    {"cards": [], "has_more": 0, "next_cursor": None},
    {"cards": [], "has_more": True, "next_cursor": "t_a"},
    {"cards": [card("t_a")], "has_more": True, "next_cursor": None},
    {"cards": [card("t_a")], "has_more": True, "next_cursor": 1},
    {"cards": [card("t_a")], "has_more": True, "next_cursor": "t_b"},
    {"cards": [], "has_more": False, "next_cursor": "t_a"},
    {"cards": [None], "has_more": False, "next_cursor": None},
    {"cards": [{"id": 1}], "has_more": False, "next_cursor": None},
    {"cards": [{"id": ""}], "has_more": False, "next_cursor": None},
    {"cards": [card("t_b"), card("t_a")], "has_more": False, "next_cursor": None},
    {"cards": [card("t_a"), card("t_a")], "has_more": False, "next_cursor": None},
    {"cards": [card(f"t_{i:04d}") for i in range(501)], "has_more": False, "next_cursor": None},
])
def test_unsupported_or_malformed_cursor_fails_closed(board_env, cp_http, no_sqlite, reply):
    client, _ = board_env
    cp_http.response = lambda query: reply
    response = client.get(URL)
    assert response.status_code == 503, response.text
    # Independent reads may already be in flight; the invalid traversal itself
    # must never replay, switch to OFFSET, or return a partial success.
    open_queries = [q for p, q in cp_http.calls if p == "/v1/cards" and q.get("order") == ["id_asc"]]
    assert len(open_queries) == 1
    assert "after" not in open_queries[0]
    assert len(cp_http.calls) == 4  # open, done, refused facets, lanes; each once
    assert all("offset" not in q for _, q in cp_http.calls)


def test_cross_page_repeated_id_fails_closed(board_env, cp_http, no_sqlite):
    client, _ = board_env
    cp_http.response = lambda q: {"cards": [card("t_a")], "has_more": "after" not in q,
                                  "next_cursor": None if "after" in q else "t_a"}
    assert client.get(URL).status_code == 503
    open_queries = [q for p, q in cp_http.calls if p == "/v1/cards" and q.get("order") == ["id_asc"]]
    assert [q.get("after") for q in open_queries] == [None, ["t_a"]]
    assert len(cp_http.calls) == 5


def test_read_budget_refuses_instead_of_partial_response(board_env, cp_http, no_sqlite):
    client, _ = board_env
    cp_http.response = lambda q: {"cards": [card(f"t_{len(cp_http.calls):04d}")], "has_more": True,
                                  "next_cursor": f"t_{len(cp_http.calls):04d}"}
    assert client.get(URL).status_code == 503
    open_queries = [q for p, q in cp_http.calls if p == "/v1/cards" and q.get("order") == ["id_asc"]]
    assert len(open_queries) == 200
    assert all("offset" not in q for q in open_queries)
    assert len(cp_http.calls) == 203


def test_outage_after_success_and_mid_scan_never_replays(board_env, cp_http, no_sqlite):
    client, _ = board_env
    cp_http.cards = [card("t_a")]
    assert client.get(URL).status_code == 200
    ak.invalidate_kanban_cache()  # Display polling intentionally reuses bounded-age inventory.
    cp_http.status = 502
    assert client.get(URL).status_code == 503
    cp_http.status = 200
    cp_http.cards = [card(f"t_{i:04d}") for i in range(501)]
    cp_http.after_page = lambda state, q: setattr(state, "status", 502)
    assert client.get(URL).status_code == 503


def test_board_polling_serves_cached_inventory_during_single_refresh(board_env, cp_http, no_sqlite, monkeypatch):
    client, _ = board_env
    clock = [100.0]
    cache = sys.modules["kanban_board_loopback_test"]._aurora._AURORA_BOARD_SWR_CACHE
    monkeypatch.setattr(cache, "_clock", lambda: clock[0])
    cp_http.cards = [card(f"t_{i:04d}") for i in range(1001)]
    assert len(columns(client.get(URL))["ready"]) == 1001
    initial_reads = len([p for p, _ in cp_http.calls if p == "/v1/cards"])
    assert initial_reads == 6
    initial_calls = len(cp_http.calls)
    route = sys.modules["kanban_board_loopback_test"]._aurora
    def refuse_recompute(*_args, **_kwargs):
        raise AssertionError("Warm display poll repeated raw copy/translation")
    # Neither raw-inventory copying nor translation nor lane HTTP belongs on
    # the warm path. CP card-read counts alone missed all three costs.
    with monkeypatch.context() as warm:
        warm.setattr(route, "get_board_snapshot", refuse_recompute)
        warm.setattr(route, "translate_board", refuse_recompute)
        columns(client.get(URL))
    assert len(cp_http.calls) == initial_calls


    entered, release, finished = Event(), Event(), Event()
    def after_page(state, query):
        if "after" not in query:
            entered.set()
            assert release.wait(10)
    cp_http.after_page = after_page
    original_worker = cache._refresh_worker
    def worker(*args):
        try:
            original_worker(*args)
        finally:
            finished.set()
    monkeypatch.setattr(cache, "_refresh_worker", worker)
    clock[0] += 3
    try:
        assert len(columns(client.get(URL))["ready"]) == 1001
        assert entered.wait(10)
        # Polling finishes while remote pagination is still blocked.
        assert len(columns(client.get(URL))["ready"]) == 1001
        assert cache.stats()["refreshing"] == 1
        # A write while the old refresh is blocked must select a new rendered
        # key; completing that old flight must never replace the new response.
        cp_http.after_page = None
        cp_http.cards = [card("t_after_write")]
        ak.invalidate_kanban_cache("t_after_write")
        assert [r["id"] for r in columns(client.get(URL))["ready"]] == ["t_after_write"]
    finally:
        release.set()
        assert finished.wait(10)
    assert [r["id"] for r in columns(client.get(URL))["ready"]] == ["t_after_write"]
    # Old flight: its captured first open page, one now-empty continuation,
    # and one done query. Each generation also reads two bounded choice facets.
    assert len([p for p, _ in cp_http.calls if p == "/v1/cards"]) == initial_reads + 9

    cp_http.after_page = None
    cp_http.cards = [card("t_changed")]
    assert [r["id"] for r in ak.get_board_snapshot()] == ["t_changed"]
    ak.invalidate_kanban_cache("t_changed")
    assert [r["id"] for r in columns(client.get(URL))["ready"]] == ["t_changed"]
    clock[0] += 31
    cp_http.status = 502
    assert client.get(URL).status_code == 503  # Expired successes cannot hide failure.


def test_rendered_board_cache_isolates_cp_endpoints(board_env, cp_http, no_sqlite, monkeypatch):
    client, _ = board_env
    cp_http.cards = [card("t_warmed")]
    assert columns(client.get(URL))["ready"][0]["id"] == "t_warmed"
    original = ak.AuroraKanbanClient()
    client_type = type(original)
    # Same fixture server under a different endpoint identity, now unavailable.
    # A warm entry for the original endpoint must not conceal its refusal.
    monkeypatch.setattr(ak, "AuroraKanbanClient", lambda: client_type(
        original.base_url.replace("127.0.0.1", "localhost"), api_token="fixture", timeout_s=2))
    cp_http.status = 502
    assert client.get(URL).status_code == 503


@pytest.mark.parametrize("done_limit", [0, 80])
@pytest.mark.parametrize("selection", ["pin", "explicit", "active", "scoped"])
def test_named_board_selectors_route_remote(board_env, cp_http, no_sqlite, monkeypatch, selection, done_limit):
    client, home = board_env
    retained = home / "kanban/boards/scratch/kanban.db"
    retained.parent.mkdir(parents=True)
    (retained.parent / "board.json").write_text('{"slug": "scratch"}')
    retained.write_bytes(b"retained local board")
    if selection == "pin":
        monkeypatch.setenv("HERMES_KANBAN_DB", str(retained))
    elif selection == "active":
        monkeypatch.setenv("HERMES_KANBAN_BOARD", "scratch")
    cp_http.cards = [card("t_remote")]
    params = {"done_limit": done_limit}
    if selection == "explicit":
        params["board"] = "scratch"
    if selection == "scoped":
        with kb.scoped_current_board("scratch"):
            response = client.get(URL, params=params)
    else:
        response = client.get(URL, params=params)
    assert [row["id"] for row in columns(response)["ready"]] == ["t_remote"]
    assert response.json()["source"] == "aurora"
    assert any(path == "/v1/cards" for path, _ in cp_http.calls)
    assert retained.read_bytes() == b"retained local board"


@pytest.mark.parametrize("cached", [False, True])
def test_named_board_raw_snapshot_routes_remote(board_env, cp_http, no_sqlite, cached):
    _, home = board_env
    cp_http.cards = [card("t_remote")]
    assert ak.get_board_snapshot(board="scratch", cached=cached) == cp_http.cards
    assert any(path == "/v1/cards" for path, _ in cp_http.calls)
    assert not (home / "kanban/boards/scratch/kanban.db").exists()


@pytest.mark.parametrize("kind", ["direct", "symlink", "hardlink"])
def test_default_db_identity_alias_routes_remote(board_env, cp_http, no_sqlite, monkeypatch, kind):
    client, home = board_env
    live = home / "kanban.db"
    live.touch()
    alias = home / "alias.db"
    if kind == "symlink":
        alias.symlink_to(live)
    elif kind == "hardlink":
        os.link(live, alias)
    else:
        alias = live
    monkeypatch.setenv("HERMES_KANBAN_DB", str(alias))
    cp_http.cards = [card("t_remote")]
    assert columns(client.get(URL))["ready"][0]["id"] == "t_remote"


def test_explicit_default_cannot_reopen_pinned_local_board(board_env, cp_http, no_sqlite, monkeypatch):
    client, home = board_env
    retained = home / "kanban/boards/scratch/kanban.db"
    retained.parent.mkdir(parents=True)
    (retained.parent / "board.json").write_text('{"slug": "scratch"}')
    retained.write_bytes(b"retained local board")
    monkeypatch.setenv("HERMES_KANBAN_DB", str(retained))
    cp_http.cards = [card("t_remote")]
    assert columns(client.get(URL, params={"board": "default"}))["ready"][0]["id"] == "t_remote"
    cp_http.calls.clear()
    ak.invalidate_kanban_cache()
    with kb.pin_first_board_resolution():
        assert columns(client.get(URL, params={"board": "default"}))["ready"][0]["id"] == "t_remote"
    assert any(path == "/v1/cards" for path, _ in cp_http.calls)
    assert retained.read_bytes() == b"retained local board"
    assert not (home / "kanban.db").exists()


def test_disabled_feature_refuses_instead_of_opening_retained_board(board_env, cp_http, no_sqlite, monkeypatch):
    client, home = board_env
    monkeypatch.setenv("HERMES_AURORA_KANBAN", "0")
    retained = home / "kanban.db"
    retained.write_bytes(b"retained local board")
    assert client.get(URL).status_code == 503
    assert cp_http.calls == []
    assert retained.read_bytes() == b"retained local board"

@pytest.mark.parametrize("params", [{}, {"done_limit": 0}, {"include_archived": "true"}])
def test_thousand_card_summary_budget_and_badges(board_env, cp_http, no_sqlite, params):
    client, _ = board_env
    heavy = {key: {"history": "x" * 4096} for key in (
        "circuit_breaker", "completion", "actionability_deadline", "continuation",
        "consolidated_tracking_obligations")}
    cp_http.cards = [card(f"t_{i:016x}", body="Card preview " * 1000, metadata=heavy,
                          circuit_breaker={"tripped": False}) for i in range(1000)]
    cp_http.cards[0].update(
        status="blocked", assignee="builder", tenant="product", priority=10,
        holds=[{"kind": "human", "title": "Approve"}],
        circuit_breaker={"tripped": True}, red=True, block_kind="needs_input",
        metadata={**heavy, "role": "builder", "human_request": {
            "question": "Proceed?", "choices": [{"id": "yes", "label": "Yes"}]}},
    )
    response = client.get(URL, params=params)
    out = columns(response)
    rows = [row for group in out.values() for row in group]
    assert len(rows) == 1000
    assert len(response.content) < 500 * 1024, len(response.content)
    blocked = out["blocked"][0]
    assert blocked["holds"] == cp_http.cards[0]["holds"]
    assert blocked["circuit_breaker"]["tripped"] is True
    assert blocked["human_request"]["question"] == "Proceed?"
    assert (blocked["lane"], blocked["tenant"], blocked["assignee"]) == ("hermes", "product", "builder")
    assert blocked["metadata"] == {"role": "builder"}
    assert blocked["needs_you"] is True
    assert all(len(row["body"]) <= 120 and row["body_truncated"] for row in rows)
    assert all(query.get("view") == ["summary"] for path, query in cp_http.calls if path == "/v1/cards")
    assert cp_http.cards[1]["metadata"] == heavy
