"""Review regressions for the ``needs_you`` board field (PR #4997). [daveey]

1. Aurora red asks that carry only ``blocking_question`` (no structured ``human_request``) still need the user.
2. The detached fact projection keeps the verdict for scheduled owner-device waits (history is captured, not dropped).
"""
from __future__ import annotations

import json
from contextlib import closing

import pytest

from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_connect as kbc
from hermes_cli.fact_contract import freeze
from plugins.kanban.dashboard import board_fact_capture
from tests.tools import test_kanban_board_needs_you_field as base_tests

api = base_tests.api
worker_home = base_tests.worker_home


def test_aurora_red_blocking_question_without_structured_request_needs_you():
    from hermes_cli import aurora_kanban as ak

    base = {"id": "review-ask", "title": "Choose", "status": "blocked", "block_kind": "needs_input", "red": True,
            "blocking_question": "Which route should we use?", "metadata": {}}
    assert ak._is_human_ask_card(base)
    assert ak.translate_card(base)["needs_you"] is True
    # Non-human exclusions survive: agent-held kinds, unmet dependencies, explicit not-red, non-blocked statuses.
    for held in ({**base, "block_kind": "dependency"}, {**base, "block_kind": "transient"},
                 {**base, "unmet_dependencies": 1}, {**base, "red": False}, {**base, "status": "ready"},
                 {**base, "status": "running"}):
        assert ak.translate_card(held)["needs_you"] is False, held
    assert ak.translate_card({"id": "plain", "status": "blocked", "block_kind": "dependency"})["needs_you"] is False


@pytest.mark.parametrize(("events", "expected"), [
    ([("scheduled", {"wake_check": "python3 /example/probe_phone_available.py"})], True),
    ([("scheduled", {"wake_check": "python3 /example/probe_phone_available.py"}), ("claimed", {})], False),
    ([("scheduled", {"wake_check": "python3 /x/sleep.py"})], False),
])
def test_detached_capture_keeps_scheduled_owner_step_verdict(api, events, expected):
    with closing(kbc.connect()) as conn:
        tid = kb.create_task(conn, title="device")
    with closing(kbc.connect()) as conn, conn:
        conn.execute("UPDATE tasks SET status='scheduled' WHERE id=?", (tid,))
        for kind, payload in events:
            conn.execute("INSERT INTO task_events (task_id, kind, payload, created_at) VALUES (?, ?, ?, 0)",
                         (tid, kind, json.dumps(payload)))
    legacy = base_tests._board(api)[tid]["needs_you"]
    with closing(kbc.connect()) as conn:
        conn.execute("BEGIN")
        captured = board_fact_capture.capture(conn)
    board = board_fact_capture.project(freeze(captured))
    detached = {t["id"]: t for col in board["columns"] for t in col["tasks"]}[tid]["needs_you"]
    assert legacy is expected and detached is expected
