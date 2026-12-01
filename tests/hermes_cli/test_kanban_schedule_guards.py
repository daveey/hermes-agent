"""Guardrails against circular-wait deadlocks and absurd 12-24h silent condition timers."""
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


# --- 2. 15-min (900s) probe-interval & HID/CI bare-sleep cap ---


def test_probe_interval_capped_at_900s_for_new_and_existing_probes(conn):
    assert kwc.MAX_CHECK_EVERY == 900
    assert kwc.normalize_every(None) == 900
    assert kwc.normalize_every(300) == 300
    assert kwc.normalize_every(60) == kwc.MIN_CHECK_EVERY
    assert kwc.normalize_every(3600) == 900
    assert kwc.normalize_every(21600) == 900

    # Legacy DB row with every=21600 is clamped to <= 900s on _after_probe.
    now = 1_800_000_000
    nxt = kwc._after_probe({"every": 21600, "next_at": now}, now, now)
    assert nxt <= now + 900


def test_refuses_bare_18h_sleep_on_hid_or_ci_condition_even_with_clock_only(conn):
    t_hid = kb.create_task(conn, title="Terraform mini HID run", assignee="default")
    with pytest.raises(ValueError, match="wake_check|15 min|900"):
        sched.schedule_task(
            conn, t_hid,
            reason=f"Waiting for natural mini HID idleness >= 600s SCHEDULED_UNTIL={_iso_after(18 * 3600)}",
            awaiting={"kind": "clock", "ref": "18h10m", "why": "natural mini HID idleness >= 600s"},
            clock_only=True,
        )

    t_ci = kb.create_task(conn, title="Wait for CI green", assignee="default")
    with pytest.raises(ValueError, match="wake_check|15 min|900"):
        sched.schedule_task(
            conn, t_ci,
            reason=f"Waiting for CI check-runs on PR #42 SCHEDULED_UNTIL={_iso_after(6 * 3600)}",
            awaiting={"kind": "clock", "ref": "6h", "why": "CI check-runs green"},
            clock_only=True,
        )


def test_allows_long_backstop_with_active_probe_capped_at_15m_and_pure_soak_clock(conn):
    t_hid = kb.create_task(conn, title="Terraform mini HID run with probe", assignee="default")
    ok = sched.schedule_task(
        conn, t_hid,
        reason=f"Waiting for natural mini HID idleness >= 600s SCHEDULED_UNTIL={_iso_after(18 * 3600)}",
        awaiting={"kind": "external", "ref": "mini-hid-idle", "why": "natural mini HID idleness >= 600s"},
        wake_check="test $(ioreg -c IOHIDSystem | awk '/HIDIdleTime/ {print int($NF/1000000000); exit}') -ge 600",
        check_every=7200,  # requested 2h -> clamped to 900s (15 min)!
    )
    assert ok is True
    state = kwc.get_state(conn, t_hid)
    assert state is not None and state["every"] == 900

    # Pure calendar deadline (not HID/CI condition, not a soak wait) still permits clock_only=True.
    t_cal = kb.create_task(conn, title="Wait for Tuesday morning release window", assignee="default")
    ok_cal = sched.schedule_task(
        conn, t_cal,
        reason=f"Calendar release window Tuesday 9am SCHEDULED_UNTIL={_iso_after(24 * 3600)}",
        awaiting={"kind": "clock", "ref": "Tuesday 9am PST", "why": "scheduled calendar release window"},
        clock_only=True,
    )
    assert ok_cal is True
