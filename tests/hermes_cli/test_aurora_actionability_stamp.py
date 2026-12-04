"""Current Aurora park contracts, not a replay of retired SQLite retain tools.

The disposable transport executes real client methods and dispatch handlers. Its
CAS is a server double: these tests prove client fencing, not PostgreSQL atomicity.
"""
from __future__ import annotations

import json
from copy import deepcopy
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest

from hermes_cli import aurora_actionability_stamp as stamp
from hermes_cli import aurora_kanban as ak
from hermes_cli import aurora_kanban_common as ak_common
from hermes_cli import aurora_kanban_dispatch as dispatch
from hermes_cli import kanban_aurora_tools as tools

NOW = 1_796_000_000


class FrozenClock(datetime):
    current = NOW

    @classmethod
    def now(cls, tz=None):
        return datetime.fromtimestamp(cls.current, tz or UTC)


class ParkTransport:
    """A private card store; delayed responses are immutable old snapshots."""

    def __init__(self):
        self.card = {"id": "t_fixture", "status": "ready", "version": 10, "metadata": {}}
        self.calls = []
        self.fence = 1
        self.delay = False
        self.fail_write = False
        self.reply_version = 11

    def request(self, method, path, *, query=None, body=None):
        body = deepcopy(dict(body or {}))
        self.calls.append((method, path, body))
        if method == "GET":
            return {"card": deepcopy(self.card), "actionability_fence_version": self.fence}
        if "expected_version" in body:
            if self.fail_write or body["expected_version"] != self.card["version"]:
                raise ak.AuroraKanbanError(409, "version conflict")
            self.card["metadata"].update(body["metadata"])
            self.card["version"] += 1
            return {"card": deepcopy(self.card)}
        if method == "POST" and path.endswith("/dependencies"):
            assert body["child_id"] == "t_parent"
            self.card.update(status="blocked", block_kind="dependency", blocked_at=stamp.iso(NOW))
        elif method == "POST" and path == "/v1/cards":
            self.card.update(body)
            if body.get("depends_on"):
                self.card.update(status="blocked", block_kind="dependency", blocked_at=stamp.iso(NOW))
        elif method == "POST" and path.endswith("/waits"):
            self.card["status"] = "scheduled"
            self.card["metadata"]["scheduled_until"] = body["wake_deadline_at"]
            pred = body.get("predicate") or {}
            waiting = [w for w in (self.card.get("waits") or []) if w.get("state") == "waiting"]
            waiting.append(
                {
                    "id": f"wait-{len(waiting) + 1}",
                    "kind": body["kind"],
                    "state": "waiting",
                    "wake_deadline_at": body["wake_deadline_at"],
                    "predicate": pred,
                }
            )
            self.card["waits"] = waiting
        elif path.endswith("/schedule") or method == "PATCH":
            self.card.update({k: v for k, v in body.items() if k not in ("metadata", "wait")})
            self.card["metadata"].update(body.get("metadata", {}))
            if path.endswith("/schedule"):
                self.card["status"] = "scheduled"
                if body.get("scheduled_until"):
                    self.card["metadata"]["scheduled_until"] = body["scheduled_until"]
                if isinstance(body.get("wait"), dict):
                    w = body["wait"]
                    self.card["waits"] = [
                        {
                            "id": "wait-sched-1",
                            "kind": w["kind"],
                            "state": "waiting",
                            "wake_deadline_at": w.get("wake_deadline_at") or body.get("scheduled_until"),
                            "predicate": dict(w.get("predicate") or {}),
                        }
                    ]
            if self.card["status"] == "blocked":
                self.card["blocked_at"] = stamp.iso(NOW)
        else:
            pytest.fail(f"unexpected request: {method} {path}")
        self.card["version"] = 11
        reply = deepcopy(self.card)
        reply["version"] = self.reply_version
        if self.delay:
            # A second park commits before the first transition response arrives.
            self.card.update(version=12, blocked_at=stamp.iso(NOW + 30))
            self.card["metadata"][stamp.KEY] = stamp.policy("blocked", kind="newer", now=NOW + 30)
        return {"card": reply}

    @property
    def stamp_writes(self):
        return [body for method, _, body in self.calls if method == "PATCH" and "expected_version" in body]


@pytest.fixture
def park(monkeypatch):
    from hermes_cli import aurora_structural

    transport = ParkTransport()
    cli = ak.AuroraKanbanClient(base_url="http://127.0.0.1:1", api_token="fixture")
    monkeypatch.setattr(cli, "_request", transport.request)
    monkeypatch.setattr(ak_common, "datetime", FrozenClock)
    monkeypatch.setattr(tools, "datetime", FrozenClock)
    monkeypatch.setattr(dispatch, "datetime", FrozenClock)
    monkeypatch.setattr(aurora_structural, "datetime", FrozenClock)
    monkeypatch.setattr(FrozenClock, "current", NOW)
    monkeypatch.setattr(ak, "is_enabled", lambda: True)
    monkeypatch.setattr(ak, "_resolve_create_owning_session", lambda *a, **kw: None)
    return transport, cli


def invoke(surface, action, cli, **values):
    if surface == "cli":
        args = SimpleNamespace(json=True, task_id="t_fixture", body="", body_file=None, **values)
        assert dispatch.try_cli_dispatch(action, args, client=cli) == 0
    else:
        result = tools.try_tool_dispatch(
            f"kanban_{action}", {"task_id": "t_fixture", **values}, client=cli, actor="fixture",
            env={"HERMES_AURORA_KANBAN": "1", "HERMES_CONTROL_PLANE_URL": "http://127.0.0.1:1"},
        )
        assert result is not None
        assert json.loads(result)["ok"] is True


@pytest.mark.parametrize("surface", ["cli", "tool"])
@pytest.mark.parametrize("action", ["link", "block"])
@pytest.mark.parametrize("delayed", [False, True])
def test_transition_reply_version_fences_delayed_park(park, surface, action, delayed):
    transport, cli = park
    transport.delay = delayed
    invoke(surface, action, cli, parent_id="t_parent", child_id="t_fixture",
           reason="private operational fixture", kind="transient")
    assert len(transport.stamp_writes) == 1
    write = transport.stamp_writes[0]
    assert write["expected_version"] == 11  # never the capability GET's current 12
    assert write["metadata"][stamp.KEY]["deadline_at"] == NOW + 86400
    record = transport.card["metadata"][stamp.KEY]
    assert record["source_kind"] == ("newer" if delayed else "linked" if action == "link" else "blocked")
    assert record["deadline_at"] == NOW + 86400 + (30 if delayed else 0)
    assert transport.card["version"] == 12


@pytest.mark.parametrize("version", [None, True, "11", -1])
@pytest.mark.parametrize("action", ["link", "block"])
def test_missing_transition_version_never_borrows_get_version(park, version, action):
    transport, cli = park
    transport.reply_version = version
    invoke("tool", action, cli, parent_id="t_parent", child_id="t_fixture",
           reason="private operational fixture", kind="transient")
    assert transport.stamp_writes == []
    assert not any(method == "GET" for method, _, _ in transport.calls)
    assert stamp.KEY not in transport.card["metadata"]


@pytest.mark.parametrize("fence", [None, True, "1", 0, 2])
def test_unadvertised_fence_leaves_missing_not_blindly_stamped(park, fence):
    transport, cli = park
    transport.fence = fence
    assert stamp.stamp(cli, "t_fixture", "blocked", kind="blocked", actor="fixture",
                       now=NOW, expected_version=10) is None
    assert transport.stamp_writes == []
    assert transport.card["metadata"] == {}


def test_failed_stamp_is_not_retried_or_renewed(park, monkeypatch):
    transport, cli = park
    transport.fail_write = True
    invoke("tool", "block", cli, reason="private fixture", kind="transient")
    assert stamp.KEY not in transport.card["metadata"]
    assert len(transport.stamp_writes) == 1
    monkeypatch.setattr(FrozenClock, "current", NOW + 60)
    transport.fail_write = False
    transport.card["block_kind"] = "dependency"
    # Linking an already blocked episode must use its original blocked_at.
    tools._stamp_link(cli, "t_fixture", {"card": deepcopy(transport.card)}, actor="fixture")
    record = transport.card["metadata"][stamp.KEY]
    assert record["stamped_at"] == NOW and record["deadline_at"] == NOW + 86400
    before = deepcopy(transport.card)
    tools._stamp_link(cli, "t_fixture", {"card": deepcopy(transport.card)}, actor="fixture")
    assert transport.card == before
    assert len(transport.stamp_writes) == 2


@pytest.mark.parametrize("surface", ["cli", "tool"])
@pytest.mark.parametrize("parents,status,policy", [
    (["t_parent"], "ready", "dependency-wait-v1"),
    ([], "blocked", "blocked-admin-review-v1"),
    ([], "ready", None),
])
def test_create_carries_deadline_in_initial_write(park, surface, parents, status, policy):
    transport, cli = park
    invoke(surface, "create", cli, title="Disposable fixture", parents=parents, status=status)
    assert transport.calls[0][:2] == ("POST", "/v1/cards")
    record = transport.card["metadata"].get(stamp.KEY)
    if policy:
        assert record == {"version": 1, "policy": policy, "status": "blocked", "source_kind": "created",
                          "stamped_at": NOW, "wake_at": None, "deadline_at": NOW + 86400,
                          "execution_authority": False}
    else:
        assert record is None
    assert len(transport.calls) == 1


@pytest.mark.parametrize(
    "surface,until",
    [
        ("cli", ""),
        ("cli", stamp.iso(NOW + 3600)),
        ("tool", stamp.iso(NOW + 3600)),
    ],
)
def test_schedule_and_wait_carry_fixed_backstop_and_grace_atomically(park, surface, until):
    transport, cli = park
    wait_spec = {"kind": "named_probe", "target": "fixture-ready", "probe_name": "fixture-ready"}
    if surface == "cli":
        invoke(
            surface,
            "schedule",
            cli,
            until=until,
            reason="Disposable producer",
            wake_check="true",
            wait=wait_spec,
        )
    else:
        invoke(
            surface,
            "wait",
            cli,
            deadline_at=until,
            note="Disposable producer",
            wake_check="true",
            wait=wait_spec,
        )
    assert len(transport.calls) == 1  # no after-the-fact GET/stamp renewal
    meta = transport.card["metadata"]
    wake = NOW + (3600 if until else 86400)
    assert meta["scheduled_until"] == stamp.iso(wake)
    wait_rec = transport.card["waits"][-1]
    pred_stamp = wait_rec["predicate"][stamp.KEY]
    assert pred_stamp["wake_at"] == wake
    assert pred_stamp["deadline_at"] == wake + 600
    assert pred_stamp["execution_authority"] is False
    assert stamp.read(transport.card, meta) == wake + 600
    before = deepcopy(transport.card)
    assert stamp.read(transport.card, meta) == wake + 600
    assert transport.card == before


@pytest.mark.parametrize("change", ["status", "wake", "reblock", "bool_deadline", "bool_stamp"])
def test_reader_rejects_unbound_or_malformed_episode_without_writes(change):
    status = "scheduled" if change == "wake" else "blocked"
    card = {"status": status, "blocked_at": stamp.iso(NOW)}
    meta = {stamp.KEY: stamp.policy(status, kind="fixture", now=NOW, wake_at=NOW + 60),
            "scheduled_until": stamp.iso(NOW + 60)}
    assert stamp.read(card, meta) is not None
    if change == "status":
        card["status"] = "ready"
    elif change == "wake":
        meta["scheduled_until"] = stamp.iso(NOW + 61)
    elif change == "reblock":
        card["blocked_at"] = stamp.iso(NOW + 121)
    else:
        meta[stamp.KEY]["deadline_at" if change == "bool_deadline" else "stamped_at"] = True
    before = deepcopy((card, meta))
    assert stamp.read(card, meta) is None
    assert (card, meta) == before


@pytest.mark.parametrize("action", ["block", "link"])
def test_control_plane_adapter_preserves_conflict_without_retry(park, monkeypatch, action):
    from hermes_cli.control_plane import ControlPlaneClient, ControlPlaneError

    transport, _ = park
    cli = ControlPlaneClient(base_url="http://127.0.0.1:1", token="fixture")
    transport.delay = True

    def request(method, path, *, query=None, body=None):
        try:
            return transport.request(method, path, query=query, body=body)
        except ak.AuroraKanbanError as exc:
            raise ControlPlaneError(str(exc), status=exc.status) from exc

    monkeypatch.setattr(cli, "request", request)
    invoke("tool", action, cli, parent_id="t_parent", child_id="t_fixture",
           reason="private operational fixture", kind="transient")
    assert [body["expected_version"] for body in transport.stamp_writes] == [11]
    assert transport.card["metadata"][stamp.KEY]["source_kind"] == "newer"
    assert transport.card["version"] == 12


@pytest.mark.parametrize("has_stamp", [False, True])
def test_old_dependency_episode_is_never_renewed_by_link(park, monkeypatch, has_stamp):
    transport, cli = park
    transport.card.update(status="blocked", block_kind="dependency", blocked_at=stamp.iso(NOW))
    if has_stamp:
        transport.card["metadata"][stamp.KEY] = stamp.policy("blocked", kind="linked", now=NOW, parents=True)
    before = deepcopy(transport.card)
    monkeypatch.setattr(FrozenClock, "current", NOW + 121)
    tools._stamp_link(cli, "t_fixture", {"card": deepcopy(transport.card)}, actor="fixture")
    assert transport.calls == []
    assert transport.card == before


def test_wait_scoped_stamp_wins_over_stale_blocked_metadata_and_checks_scheduled_until(park, monkeypatch):
    from hermes_cli import aurora_structural

    monkeypatch.setattr(aurora_structural, "datetime", FrozenClock)
    transport, cli = park

    # Episode 1: card blocks and records a blocked stamp in cards.metadata["actionability_deadline"].
    invoke("tool", "block", cli, reason="waiting on transient dependency", kind="transient")
    assert transport.card["metadata"][stamp.KEY]["status"] == "blocked"
    assert transport.card["metadata"][stamp.KEY]["deadline_at"] == NOW + 86400

    # Episode 2: later worker run parks into scheduled via kanban_wait (/waits).
    # Real CP leaves the old blocked record in cards.metadata[stamp.KEY] and writes the new stamp only on card.waits.
    monkeypatch.setattr(FrozenClock, "current", NOW + 300)
    wake_target = NOW + 3900
    invoke(
        "tool",
        "wait",
        cli,
        wait={"kind": "github_pr_checks", "repo": "softmax-universe/daveey-hermes", "pr_number": 5280},
        deadline_at=stamp.iso(wake_target),
    )
    assert transport.card["status"] == "scheduled"
    assert transport.card["metadata"][stamp.KEY]["status"] == "blocked"
    assert stamp.read(transport.card, transport.card["metadata"]) == wake_target + 600

    # Multi-wait fan-in: when a second wait has an earlier wake_deadline_at and CP projects min(deadlines)
    # onto metadata.scheduled_until, read() binds to the earliest active wait's stamp.
    earlier_wake = NOW + 1500
    invoke(
        "tool",
        "wait",
        cli,
        wait={"kind": "card_state", "target_card_id": "t_prereq"},
        deadline_at=stamp.iso(earlier_wake),
    )
    assert len(transport.card["waits"]) == 2
    transport.card["metadata"]["scheduled_until"] = stamp.iso(earlier_wake)
    assert stamp.read(transport.card, transport.card["metadata"]) == earlier_wake + 600

    # If metadata.scheduled_until moves away from all active waits, read() rejects the stale stamps.
    transport.card["metadata"]["scheduled_until"] = stamp.iso(earlier_wake + 99)
    assert stamp.read(transport.card, transport.card["metadata"]) is None
