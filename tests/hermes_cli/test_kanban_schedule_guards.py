"""Guardrails against circular-wait deadlocks."""
from __future__ import annotations

import time
import pytest

from hermes_cli import kanban_awaiting as kaw
from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_connect as kbc
from hermes_cli import kanban_db_schedule as sched
from hermes_cli import kanban_wake_check as kwc


@pytest.fixture
def conn(tmp_path, monkeypatch):
    home = tmp_path / ".hermes"
    home.mkdir(parents=True)
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setenv("HERMES_KANBAN_WAKE_DRYRUN", "0")
    kb.init_db()
    with kbc.connect_closing() as c:
        yield c


def _iso_after(seconds: int) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() + seconds))


# --- 1. Circular-wait deadlock guard ---


def test_refuses_parking_parent_waiting_on_direct_or_transitive_descendant(conn):
    a = kb.create_task(conn, title="Parent card A", assignee="default")
    b = kb.create_task(conn, title="Child card B", assignee="default", parents=[a])
    c = kb.create_task(conn, title="Grandchild card C", assignee="default", parents=[b])
    assert kb.get_task(conn, b).status == "todo"
    assert kb.get_task(conn, c).status == "todo"

    # Case 1: Gateway-qualified card ref pointing at direct descendant B -> MUST refuse!
    with pytest.raises(kaw.AwaitingError, match="descendant"):
        sched.schedule_task(
            conn, a,
            reason=f"Waiting on {b} to finish SCHEDULED_UNTIL={_iso_after(1800)}",
            awaiting={"kind": "card", "ref": b, "gateway": "hermes-hub", "why": "waiting on child"},
            clock_only=True,
        )

    # Case 2: Non-card awaiting (clock/external) whose reason waits on direct child B -> MUST refuse!
    with pytest.raises(kaw.AwaitingError, match="descendant"):
        sched.schedule_task(
            conn, a,
            reason=f"Waiting on todo child {b} to complete SCHEDULED_UNTIL={_iso_after(1800)}",
            awaiting={"kind": "clock", "ref": "7.5h wait", "why": f"waiting for {b}"},
            clock_only=True,
        )

    # Case 3: Transitive grandchild C -> MUST refuse!
    with pytest.raises(kaw.AwaitingError, match="descendant"):
        sched.schedule_task(
            conn, a,
            reason=f"Waiting on grandchild {c} SCHEDULED_UNTIL={_iso_after(1800)}",
            awaiting={"kind": "external", "ref": c, "why": "waiting on grandchild"},
            wake_check=f"true {c}",
        )


def test_allows_parking_waiting_on_unrelated_live_card(conn):
    a = kb.create_task(conn, title="Card A", assignee="default")
    other = kb.create_task(conn, title="Unrelated live card", assignee="default")
    ok = sched.schedule_task(
        conn, a,
        reason=f"Waiting on unrelated {other} SCHEDULED_UNTIL={_iso_after(1800)}",
        awaiting={"kind": "card", "ref": other, "why": "unrelated producer"},
        wake_check=f"hermes kanban wait-check task {other} --until done",
    )
    assert ok is True
    assert kb.get_task(conn, a).status == "scheduled"
