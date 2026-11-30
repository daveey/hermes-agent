"""Focused owner-release guard regressions, included in ordinary CI (no Board opt-in)."""
import os
import subprocess
import sys
from types import SimpleNamespace

import pytest

from hermes_cli import kanban_db as kb, kanban_owner_instruction as owner
from hermes_cli import kanban_release as release, kanban_scope_renewal as renewal
from tests.hermes_cli import test_kanban_owner_instruction as helpers
from tests.hermes_cli import test_native_owner_release_cli as sockets
from tools import origin_cli_bridge as bridge
from tools.environments.local import build_subprocess_env

board = helpers.board
admitted = helpers.admitted
live = helpers.live


def captured(conn, tid):
    episode = renewal.key(release._newest_stop(conn, tid))
    return episode, owner.capture(conn, tid, episode)


@pytest.mark.parametrize("block_kind", ["needs_input", "capability"])
def test_block_kind_alone_stays_held(live, block_kind):
    conn, _, _, tid, _ = live
    episode, instruction = captured(conn, tid)
    with kb.write_txn(conn):
        conn.execute("UPDATE tasks SET human_request=NULL,block_kind=? WHERE id=?", (block_kind, tid))
    before = helpers.fixtures.written(conn, tid)
    with pytest.raises(ValueError, match="human_action_required"):
        instruction.checked(conn, tid, episode, 10)
    assert helpers.fixtures.written(conn, tid) == before
    assert kb.get_task(conn, tid).status == "triage"


@pytest.mark.parametrize("variation", ["forged", "writer"])
def test_release_checks_instruction_type_and_writer_before_using_it(live, monkeypatch, variation):
    conn, _, _, tid, _ = live
    _, instruction = captured(conn, tid)

    def forbidden(*args):
        pytest.fail("invalid instruction/writer reached live instruction execution")

    monkeypatch.setattr(owner.Instruction, "checked", forbidden)
    state = SimpleNamespace(tid=tid, runs=10, capability_episodes=(),
        instruction=SimpleNamespace(checked=forbidden) if variation == "forged" else instruction,
        writer=None if variation == "forged" else ("human", "forged", "test"))
    before = helpers.fixtures.written(conn, tid)
    with pytest.raises(release._Refusal, match="instruction cannot override a writer"):
        release._release(conn, {}, state)
    assert helpers.fixtures.written(conn, tid) == before


@pytest.mark.parametrize("kind,authority", [("human", "chat"), ("agent", "human")])
def test_owner_proof_cannot_upgrade_another_actor(live, kind, authority):
    conn, _, _, tid, _ = live
    episode, instruction = captured(conn, tid)
    comment = helpers.scope.mandate(conn, tid, session="chat-1")
    with pytest.raises(renewal.RenewalRefused, match="only the authenticated owning chat"):
        renewal.prepare(conn, tid, episode=episode, comment_id=comment, reason="owner instruction",
            actor=renewal.Actor(kind, "chat-1", authority), allowance_only=True, owner_message=instruction.proof)


def test_captured_stop_cannot_name_a_successor_inside_same_second(live):
    conn, _, _, tid, _ = live
    episode, instruction = captured(conn, tid)
    stopped_at = release._newest_stop(conn, tid)["created_at"]
    with kb.write_txn(conn):
        kb._append_event(conn, tid, "spend_budget_triaged", {"reason": "Spend budget: successor"})
        conn.execute("UPDATE task_events SET created_at=? WHERE id=(SELECT MAX(id) FROM task_events WHERE task_id=?)", (stopped_at, tid))
    with pytest.raises(ValueError, match="stop episode changed"):
        instruction.checked(conn, tid, episode, 10)


@pytest.mark.parametrize("allowance_state", ["active", "invalidated"])
def test_owner_instruction_supersedes_exhausted_allowance_but_ambient_agent_does_not(live, monkeypatch, allowance_state):
    from hermes_cli import kanban_allowance_observation as observation, kanban_spend_allowance as allowance
    conn, _, _, tid, _ = live
    _, instruction = captured(conn, tid)
    monkeypatch.setattr(allowance, "history", lambda *args: ["existing reviewer allowance"])
    monkeypatch.setattr(observation, "board_state", lambda *args: {"state": allowance_state, "remaining": 0})
    monkeypatch.setattr(release, "agent_allowance_refusal", lambda *args: "allowance_exhausted")
    state = SimpleNamespace(tid=tid, writer=("agent", "chat-1", "native-owner-instruction"),
                            authority="chat", instruction=instruction)
    release._board_allowance(conn, state)
    assert state.supersede and not state.keep_allowance
    state.instruction = None
    with pytest.raises(release._Refusal) as caught:
        release._board_allowance(conn, state)
    assert caught.value.code == ("allowance_invalidated" if allowance_state == "invalidated" else "allowance_exhausted")
    assert not state.supersede and not state.keep_allowance


def test_actual_owner_tool_releases_invalidated_allowance(live, monkeypatch):
    import json
    from hermes_cli import kanban_allowance_observation as observation, kanban_spend_allowance as allowance
    from tools import kanban_release_tools as tool
    conn, _, _, tid, _ = live
    monkeypatch.setattr(allowance, "history", lambda *args: True)
    monkeypatch.setattr(observation, "board_state", lambda *args: {"state": "invalidated"})
    result = json.loads(tool.handle({"task_id": tid}))
    assert result["ok"] and result["allowance_superseded"], result
    assert result["release_receipt"]["actor_kind"] == "agent"
    assert kb.get_task(conn, tid).status == "ready"
    assert release._release_event(conn, tid) is not None


def test_unsynced_renewal_rechecks_new_physical_hold_before_appending(live, monkeypatch):
    conn, _, _, tid, _ = live
    _, instruction = captured(conn, tid)
    comment = helpers.scope.mandate(conn, tid, session="chat-1")
    original = renewal.prepare

    def interleave(*args, **kwargs):
        payload = original(*args, **kwargs)
        with kb.write_txn(conn):
            conn.execute("UPDATE tasks SET block_kind='capability',human_request=NULL WHERE id=?", (tid,))
        return payload

    monkeypatch.setattr(renewal, "prepare", interleave)
    with pytest.raises(ValueError, match="human_action_required"):
        owner.renew_instruction(conn, instruction, comment, "owner instruction", None, True)
    assert not conn.execute("SELECT 1 FROM task_events WHERE task_id=? AND kind='scope_renewed'", (tid,)).fetchone()
    assert kb.get_task(conn, tid).status == "triage"


@pytest.mark.parametrize("extra", [
    ["--episode", "01a216f3-6633-7617-9d00-d3779607ae0b"],
    ["--capability-episode", "01a21357-6500-7f4a-9891-c1bf7cdd4ca3"],
    ["--note", "override"], ["--seen-release", "receipt"], ["--fresh-after-expiry", "intent"],
])
def test_actual_owner_cli_refuses_overrides_before_dispatch(live, monkeypatch, extra):
    conn, _, _, tid, _ = live
    launch = sockets.launch(monkeypatch)
    before = helpers.fixtures.written(conn, tid)
    try:
        env = build_subprocess_env(scrub_secrets=True)
        env["PYTHONPATH"], env[bridge.ENV_KEY] = os.getcwd(), launch.locator
        result = subprocess.run([sys.executable, "-m", "hermes_cli.main", "kanban", "release", tid,
            "--owner-message", "--json", *extra], env=env, pass_fds=(launch.child_fd,),
            capture_output=True, text=True, timeout=30, check=False)
        assert result.returncode == 2 and "no overrides" in result.stderr, (result.stdout, result.stderr)
        assert launch.retire() == []
        assert kb.get_task(conn, tid).status == "triage"
        assert helpers.fixtures.written(conn, tid) == before
    finally:
        sockets.close(launch)
