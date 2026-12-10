"""Historical local-board controls retained as an explicit, test-only oracle."""

from __future__ import annotations

from tests._fixtures.kanban_sqlite import local_kanban_oracle
import importlib.util
from pathlib import Path
import sys
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from hermes_cli import aurora_kanban as ak
from tests._fixtures.kanban_sqlite import kanban_db as kb
from tests._fixtures.kanban_sqlite import kanban_db_connect as kbc
from tests.plugins import test_kanban_aurora_board as remote_board

cp_http = remote_board.cp_http
columns, card, URL = remote_board.columns, remote_board.card, remote_board.URL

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
    current_cache_key = ak.board_snapshot_cache_key

    def historical_cache_key(*, board=None):
        # This frozen local-storage oracle predates unconditional retirement.
        # Reproduce its ownership fence here, never in the production adapter.
        if not kbc._paths_refer_to_same_db(
            kb.kanban_db_path(board=board), kb.kanban_home() / "kanban.db",
        ):
            return None
        return current_cache_key(board=board)

    monkeypatch.setattr(ak, "board_snapshot_cache_key", historical_cache_key)
    path = Path(__file__).resolve().parents[2] / "tests/_fixtures/kanban_sqlite/plugin_api.py"
    spec = importlib.util.spec_from_file_location("kanban_board_loopback_test", path)
    assert spec is not None and spec.loader is not None
    plugin = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, spec.name, plugin)
    spec.loader.exec_module(plugin)
    app = FastAPI()
    app.include_router(plugin.router, prefix="/api/plugins/kanban")
    with TestClient(app) as client:
        yield client, home

@pytest.mark.parametrize("limit,expected", [(None, 80), (0, 85), (1, 1)])
def test_local_board_done_limit_matches_remote_contract(board_env, cp_http, monkeypatch, limit, expected):
    client, _ = board_env
    monkeypatch.setenv("HERMES_AURORA_KANBAN", "0")
    with kbc.connect() as conn:
        conn.executemany(
            "INSERT INTO tasks (id, title, status, created_at, completed_at) VALUES (?, 'history', 'done', 1, ?)",
            [(f"t_{i:04d}", i + 1) for i in range(85)],
        )
        conn.commit()
    response = client.get(URL, params={} if limit is None else {"done_limit": limit})
    assert [row["id"] for row in columns(response)["done"]] == [f"t_{i:04d}" for i in reversed(range(85))][:expected]
    assert response.json()["done_total"] == 85
    assert response.json()["done_truncated"] is (expected < 85)
    assert cp_http.calls == []

@pytest.mark.parametrize("selection", ["pin", "explicit", "active", "scoped"])
def test_local_selector_keeps_real_sqlite_board(board_env, cp_http, monkeypatch, selection):
    client, home = board_env
    monkeypatch.setenv("HERMES_AURORA_KANBAN", "0")
    kb.create_board("scratch")
    with kb.scoped_current_board("scratch"):
        with kbc.connect() as conn:
            conn.execute("INSERT INTO tasks (id, title, status, created_at) VALUES ('t_local', 'local', 'todo', 1)")
            conn.commit()
    monkeypatch.setenv("HERMES_AURORA_KANBAN", "1")
    if selection == "pin":
        monkeypatch.setenv("HERMES_KANBAN_DB", str(home / "kanban/boards/scratch/kanban.db"))
    elif selection == "active":
        monkeypatch.setenv("HERMES_KANBAN_BOARD", "scratch")
    params = {"board": "scratch"} if selection == "explicit" else {}
    if selection == "scoped":
        with kb.scoped_current_board("scratch"):
            out = columns(client.get(URL, params=params))
    else:
        out = columns(client.get(URL, params=params))
    assert [row["id"] for row in out["todo"]] == ["t_local"]
    assert cp_http.calls == []

def test_explicit_default_keeps_existing_pin_precedence(board_env, cp_http, monkeypatch):
    client, home = board_env
    monkeypatch.setenv("HERMES_AURORA_KANBAN", "0")
    kb.create_board("scratch")
    path = kb.kanban_db_path(board="scratch")
    with kbc.connect(board="scratch") as conn:
        conn.execute("INSERT INTO tasks (id, title, status, created_at) VALUES ('t_local', 'local', 'todo', 1)")
        conn.commit()
    monkeypatch.setenv("HERMES_AURORA_KANBAN", "1")
    monkeypatch.setenv("HERMES_KANBAN_DB", str(path))
    cp_http.cards = [card("t_remote")]
    assert columns(client.get(URL, params={"board": "default"}))["ready"][0]["id"] == "t_remote"
    cp_http.calls.clear()
    with kb.pin_first_board_resolution():
        assert columns(client.get(URL, params={"board": "default"}))["todo"][0]["id"] == "t_local"
    assert cp_http.calls == []
    assert not (home / "kanban.db").exists()

def test_disabled_feature_retains_default_sqlite(board_env, cp_http, monkeypatch):
    client, _ = board_env
    monkeypatch.setenv("HERMES_AURORA_KANBAN", "0")
    with kbc.connect() as conn:
        conn.execute("INSERT INTO tasks (id, title, status, created_at) VALUES ('t_local', 'local', 'todo', 1)")
        conn.commit()
    assert columns(client.get(URL))["todo"][0]["id"] == "t_local"
    assert cp_http.calls == []
