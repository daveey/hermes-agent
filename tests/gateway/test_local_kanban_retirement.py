"""Legacy local card policies never authorize a managed worker after cutover."""
import asyncio
import json
import sqlite3
from types import SimpleNamespace

import pytest

from agent.kanban_turn_recovery import worker_claim_is_live
from gateway import session_kanban
from persistence.core.errors import AuthorityRefusal


@pytest.fixture
def retained_board(tmp_path, monkeypatch):
    path = tmp_path / "kanban.db"
    path.write_bytes(b"retained local board; must not be opened or mutated")
    monkeypatch.setenv("HERMES_KANBAN_TASK", "t_legacy")
    monkeypatch.setenv("HERMES_KANBAN_DB", str(path))
    monkeypatch.setenv("HERMES_KANBAN_RUN_ID", "1")
    monkeypatch.setenv("HERMES_KANBAN_CLAIM_LOCK", "claim")
    monkeypatch.setattr(sqlite3, "connect", lambda *a, **kw: pytest.fail("local board engine accessed"))
    before = path.read_bytes()
    yield path
    assert path.read_bytes() == before


def test_local_board_cannot_authorize_retry_even_with_remote_carriers(retained_board, monkeypatch):
    monkeypatch.setenv("HERMES_CONTROL_PLANE_CARD_ID", "t_legacy")
    monkeypatch.setenv("HERMES_CONTROL_PLANE_RUN_ID", "remote-run")
    monkeypatch.setenv("HERMES_CONTROL_PLANE_LEASE_TOKEN", "remote-lease")
    monkeypatch.setattr("agent.kanban_turn_recovery._aurora_claim_is_live",
                        lambda *a, **kw: pytest.fail("legacy carrier was reinterpreted as remote authority"))
    assert worker_claim_is_live() is False
    assert worker_claim_is_live(task_id="t_legacy", db_path=str(retained_board)) is False


def test_local_claim_submission_and_result_refuse_before_io(retained_board):
    params = {"db": str(retained_board), "task_id": "t_legacy", "run_id": 1, "claim_lock": "claim"}
    for operation in (lambda: session_kanban.build_kanban_policy(None, params, {}),
                      lambda: asyncio.run(session_kanban.run_task(None, params)),
                      lambda: session_kanban.worker_result(retained_board, params)):
        with pytest.raises(AuthorityRefusal, match="local_kanban_retired"):
            operation()


def test_frozen_local_policy_cannot_enter_model_or_publish_result(retained_board):
    frame = {"policy": {"kanban_json": json.dumps({"db": str(retained_board)})}, "text": "must not run"}
    agent = SimpleNamespace(run_conversation=lambda *a, **kw: pytest.fail("retired policy entered model"))
    with pytest.raises(AuthorityRefusal, match="local_kanban_retired"):
        session_kanban.bind_worker_context(frame)
    with pytest.raises(AuthorityRefusal, match="local_kanban_retired"):
        session_kanban._run_worker_turns(agent, frame, [])
