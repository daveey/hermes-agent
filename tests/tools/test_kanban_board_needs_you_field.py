"""``GET /board`` rows carry the canonical ``needs_you`` verdict. [daveey]

The sidebar Blocked section used to count every ``blocked`` card. Lanes ``you``, the session panel and the filter bar
use ``kanban_open_asks.needs_you``; the board row now carries that verdict so the Desktop never re-derives it.
"""
from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path

import pytest

from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_connect as kbc
from hermes_cli.kanban_open_asks import board_needs_you, needs_you
import tools.kanban_tools as kt
from tests.tools import test_kanban_comment_injection as inj

worker_home = inj.worker_home

HR = {"action": "Choose a route", "why_human": "Only you know", "interaction": "reply",
      "scope": "This card", "evidence": "A choice is needed"}


@pytest.fixture
def api(worker_home, monkeypatch):
    spec = importlib.util.spec_from_file_location(
        "kanban_dash_api_needs_you", Path(kt.__file__).resolve().parents[1] / "plugins/kanban/dashboard/plugin_api.py")
    mod = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, spec.name, mod)
    spec.loader.exec_module(mod)
    return mod


def _card(conn, title, status, *, block_kind=None, human_request=None, event=None):
    tid = kb.create_task(conn, title=title)
    conn.execute("UPDATE tasks SET status=?, block_kind=?, human_request=? WHERE id=?",
                 (status, block_kind, json.dumps(human_request) if human_request else None, tid))
    if event:
        conn.execute("INSERT INTO task_events (task_id, kind, payload, created_at) VALUES (?, ?, ?, 0)",
                     (tid, event[0], json.dumps(event[1])))
    conn.commit()
    return tid


def _board(api):
    board = api._get_board_uncached(None, False, None, None, None)
    return {t["id"]: t for col in board["columns"] for t in col["tasks"]}


def test_board_rows_carry_the_canonical_needs_you_set(api):
    conn = kbc.connect()
    try:
        ids = {
            "ask": _card(conn, "ask", "blocked", block_kind="needs_input", human_request=HR),
            "triage_ask": _card(conn, "triage ask", "triage", block_kind="capability", human_request=HR),
            "dependency": _card(conn, "dep", "blocked", block_kind="dependency"),
            "transient": _card(conn, "transient", "blocked", block_kind="transient"),
            "bare_input": _card(conn, "bare", "blocked", block_kind="needs_input"),
            "triage_held": _card(conn, "held", "triage"),
            "timer": _card(conn, "timer", "scheduled", event=("scheduled", {"wake_check": "python3 /x/sleep.py"})),
            "owner_step": _card(conn, "device", "scheduled", event=("scheduled", {
                "wake_check": "python3 /example/probe_phone_available.py"})),
            "passive": _card(conn, "passive", "scheduled", event=("scheduled", {
                "wake_check": "python3 /example/passive_turn_capture.py"})),
            "ready": _card(conn, "ready", "ready"),
        }
    finally:
        conn.close()
    rows = _board(api)
    got = {name for name, tid in ids.items() if rows[tid]["needs_you"]}
    assert got == {"ask", "triage_ask", "owner_step"}
    # Every row states the field (a gateway without it is told apart by its absence).
    assert all(isinstance(r["needs_you"], bool) for r in rows.values())
    # The same set the shared predicate gives on the lane-shaped cards.
    for name, tid in ids.items():
        row = rows[tid]
        events = [{"kind": e.kind, "payload": e.payload} for e in _events(tid)]
        assert row["needs_you"] is needs_you({**row, "events": events}), name


def _events(tid):
    conn = kbc.connect()
    try:
        return kb.list_events(conn, tid)
    finally:
        conn.close()


@pytest.mark.parametrize(("card", "expected"), [
    ({"status": "blocked", "block_kind": "needs_input", "human_request": HR}, True),
    ({"status": "blocked", "block_kind": "dependency"}, False),
    ({"status": "blocked", "stale": True, "human_request": HR}, False),
    ({"status": "running", "human_request": HR}, False),
    ({"status": "done", "wait": {"wait_state": "human"}}, False),
])
def test_board_needs_you_matches_the_shared_predicate(card, expected):
    assert board_needs_you(card) is expected is needs_you(card)


def test_aurora_translated_cards_carry_the_field():
    from hermes_cli.aurora_kanban import translate_card

    blocked = translate_card({"id": "t_1", "status": "blocked", "block_kind": "dependency"})
    ready = translate_card({"id": "t_2", "status": "ready"})
    assert blocked["needs_you"] is False and ready["needs_you"] is False
