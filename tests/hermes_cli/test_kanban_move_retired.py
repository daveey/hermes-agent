"""A retired move destination is permanent, unlike an active registry hold."""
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
