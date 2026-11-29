"""Stale external polls after a real pickup/park/reclaim, with the feed withheld."""
from __future__ import annotations

import time

import pytest

from hermes_cli import kanban_db as kb
from hermes_cli import kanban_external_watch as external
from hermes_cli import kanban_sync_client as client
from hermes_cli import kanban_wake_check as wake
from tests.hermes_cli import test_kanban_wake_check_home as helpers
from tests.hermes_cli import test_kanban_sync_apply_budget as budget_helpers

# Reuse the real two-store pickup/lease/sync harness; its Board transport is in-memory.
gws = helpers.gws
conn = budget_helpers.conn


@pytest.mark.parametrize("case", ["unsynced", "off", "writer", "missing", "unpublished"])
def test_local_contract_never_opens_http(conn, monkeypatch, case):
    from hermes_cli import kanban_db_sync as sync
    from hermes_cli.kanban_external_wake_freshness import current
    states = {"unsynced": None, "off": {"mode": "off"}}
    calls = []
    monkeypatch.setattr(client, "Hub", lambda ident: calls.append(ident))
    monkeypatch.setattr(client, "load_identity", lambda: None)
    tid = "t_0000000000000001"
    if case in {"unpublished", "writer"}:
        sync.apply_remote_changes(conn, [budget_helpers._ch(1, "tasks", tid, budget_helpers._task_fields())],
                                  new_cursor=1, observers=False)
        if case == "unpublished":
            conn.execute("UPDATE tasks SET sync_version=NULL WHERE id=?", (tid,))
    monkeypatch.setattr(sync, "sync_state", lambda c: states.get(case, {"mode": "primary", "board_id": "default"}))
    if case == "writer":
        with kb.write_txn(conn):
            assert current(conn, tid) is False
    else:
        assert current(conn, tid) is (case in {"unsynced", "off"})
    assert calls == []


@pytest.mark.parametrize("completed", [False, True])
def test_remote_successor_vetoes_stale_home_external_poll(gws, tmp_path, monkeypatch, completed):
    home, worker = gws
    tid = helpers._relayed_park(home, worker, tmp_path / "release-flag")
    home.round()
    assert kb.get_task(home.conn, tid).status == "scheduled"
    worker.enter()
    with kb.write_txn(worker.conn):
        assert wake._wake(worker.conn, tid, wake.CONDITION_MET_EVENT, {"output": "build done"})
    worker.round()
    worker.tick()
    assert kb.get_task(worker.conn, tid).status == "running"
    if completed:
        assert kb.complete_task(worker.conn, tid, result="remote result",
                                expected_run_id=kb.get_task(worker.conn, tid).current_run_id)
        worker.round()
    canonical = "done" if completed else "running"
    assert worker.svc.board("default")["rows"]["tasks"][tid]["status"] == canonical
    home.enter()
    assert kb.get_task(home.conn, tid).status == "scheduled"  # neither successor page was pulled
    monkeypatch.setattr(client, "load_identity", lambda: home.svc.hub(home.name).ident)
    monkeypatch.setattr(client, "Hub", lambda ident: home.svc.hub(home.name))
    before = [e.uid for e in kb.list_events(home.conn, tid)]
    assert external.apply_poll(home.conn, tid, {"terminal": True, "job": "succeeded", "service": "ok"},
                               now=time.time(), adapter="github_run", scope="o/r") is None
    assert [e.uid for e in kb.list_events(home.conn, tid)] == before
    home.round()
    assert kb.get_task(home.conn, tid).status == canonical
    assert worker.svc.board("default")["rows"]["tasks"][tid]["status"] == canonical
