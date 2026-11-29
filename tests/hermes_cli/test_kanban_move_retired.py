"""A retired move destination is permanent, unlike an active registry hold."""
import json
import time

import pytest

from hermes_cli import kanban_move as km
from hermes_cli import kanban_worker_node as wn
from tests.hermes_cli import test_kanban_move as helpers

svc = helpers.svc
gws = helpers.gws


@pytest.mark.parametrize("state,held,expected", [
    ("revoked", True, "machine_retired"),
    (None, False, "machine_retired"),
    ("active", True, "no_machine"),
    ("active", False, "placement_unavailable"),  # stale, but not retired
])
@pytest.mark.parametrize("force", [False, True])
def test_retired_destination_uses_fresh_registry(gws, state, held, expected, force):
    hub, _ = gws
    tid, _ = helpers._running_hub_card(hub)
    target = "worker-retired"
    machines = dict(helpers.MACHINES)
    if state is not None:
        machines[target] = {"name": target, "state": state, "labels": ["linux"],
                            "hold": held, "hold_reason": "worker-scaler: consolidate", "last_seen": 0}
    calls = []

    def fetch():
        calls.append(True)
        return {"me": helpers.HUB, "machines": list(machines.values())}

    wn.set_registry_fetch(fetch)
    with pytest.raises(km.MoveRefused) as err:
        km.check(hub.conn, tid, [f"machine:{target}"], me=helpers.HUB, force=force)
    assert calls == [True]
    assert err.value.code == expected
    if expected == "machine_retired":
        message = str(err.value)
        assert target in message
        assert f"state={state or 'absent'}" in message
        assert f"hold_reason={('worker-scaler: consolidate' if state else 'unavailable (machine absent)')!r}" in message
        assert "will not run this card again" in message
        assert "archived off-box" in message
        assert "pool or to another machine" in message
        assert "recover from other copies" in message


@pytest.mark.parametrize("labels,machines", [
    (["linux"], {}),
    (["machine:a", "machine:b"], {}),
    (["machine:a"], {"a": {"state": "active", "hold": True}}),
])
def test_only_one_retired_machine_pin_gets_permanent_refusal(labels, machines):
    km._refuse_retired_target(labels, machines)


def test_empty_successful_registry_still_proves_destination_absent():
    with pytest.raises(km.MoveRefused, match="state=absent") as err:
        km._refuse_retired_target(["machine:a"], {})
    assert err.value.code == "machine_retired"


@pytest.mark.parametrize("kind", ["claimed", "worker_bound"])
@pytest.mark.parametrize("offsets,expected", [
    ([-10], "machine_reenrolled"), ([0], None), ([10], None), ([], None),
    ([-20, -10], "machine_reenrolled"), ([-10, 10], None),
])
def test_reenrolled_target_checks_run_start_not_event_time(gws, kind, offsets, expected):
    hub, _ = gws
    tid, _ = helpers._running_hub_card(hub)
    enrolled = int(time.time()) * 1000 - 100_000
    target = helpers.WORKER
    machines = {name: dict(entry) for name, entry in helpers.MACHINES.items()}
    machines[target]["enrolled_at"] = enrolled
    for offset in offsets:
        started = enrolled // 1000 + offset
        run_id = hub.conn.execute(
            "INSERT INTO task_runs(task_id, status, started_at) VALUES (?, 'released', ?)",
            (tid, started)).lastrowid
        hub.conn.execute(
            "INSERT INTO task_events(task_id, kind, payload, run_id, created_at) VALUES (?, ?, ?, ?, ?)",
            (tid, kind, json.dumps({"holder": target}), run_id, enrolled // 1000 + 50))
        hub.conn.commit()
    kwargs = {"machines": machines, "me": helpers.HUB, "host_reason": "recover workspace on target"}
    if expected:
        with pytest.raises(km.MoveRefused) as err:
            km.check(hub.conn, tid, [f"machine:{target}"], **kwargs)
        assert err.value.code == expected
        message = str(err.value)
        assert target in message and str(enrolled) in message
        assert str(enrolled // 1000 + max(offsets)) in message
        assert "current disk" in message and "archived off-box" in message
        assert "pool or to another machine" in message
    else:
        assert km.check(hub.conn, tid, [f"machine:{target}"], **kwargs)["matches"] == [target]
