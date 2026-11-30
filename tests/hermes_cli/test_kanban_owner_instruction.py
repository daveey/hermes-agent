"""Owner instructions use real durable chat custody; no synthetic human writer."""

import json
import time
import os
import subprocess
import sys

import pytest

from agent import origin_turn_custody as custody
from hermes_cli import kanban_db as kb, kanban_owner_instruction as owner
from hermes_cli import kanban_release as legacy, kanban_scope_renewal as renewal
from tests.hermes_cli import test_origin_turn_custody as native
from tests.hermes_cli import test_kanban_release as fixtures
from tests.hermes_cli import test_kanban_scope_renewal as scope
from tools import kanban_release_tools as tool

board = fixtures.board
admitted = native.admitted


@pytest.fixture
def live(board, admitted, monkeypatch):
    agent, state, lease = admitted
    from tools.process_registry_ownership import capture_canonical_scope
    from hermes_cli.kanban_db_sync import uuid7
    tid = fixtures.spend_stopped(board)
    scope.link(board, tid, session="chat-1", gateway="macbook")
    path = board.execute("PRAGMA database_list").fetchone()[2]
    monkeypatch.setenv("HERMES_KANBAN_DB", path)
    monkeypatch.setattr("agent.subagent_lifecycle.get_active_subagent_parent", lambda: agent)
    agent._input_origin = "human"
    agent._turn_author = None
    agent._current_turn_id = "turn-1"

    def submit(text, *, at=None, kind=None):
        uid = uuid7()
        message = state.append_message("chat-1", "user", text, message_uid=uid, display_kind=kind,
            timestamp=time.time() if at is None else at, turn_lease_holder=lease.holder)
        capture_canonical_scope(agent, {"message_uid": uid, "content": text})
        return message

    submit(f"release {tid}")
    with custody.scope(lease):
        yield board, agent, lease, tid, submit


def test_actual_tool_releases_as_agent_and_duplicate_is_idempotent(live):
    conn, _, _, tid, _ = live
    out = json.loads(tool.handle({"task_id": tid}))
    assert out["ok"], out
    assert out["runs"] == 10 and out["execution_started"] is False
    assert kb.get_task(conn, tid).status == "ready"
    receipt = out["release_receipt"]
    assert receipt["actor_kind"] == "agent" and receipt["actor_session"] == "chat-1"
    assert receipt["owner_message"]["task"] == tid

    before = fixtures.written(conn, tid)
    again = json.loads(tool.handle({"task_id": tid}))
    assert again["ok"] and again["outcome"] == "already_released"
    assert again["release_receipt"] == receipt
    assert fixtures.written(conn, tid) == before


@pytest.mark.parametrize("text", ["hello", "do not release {task}", "Example: release {task}",
    "release t_0123456789abcdef", "release {task} with 7 more runs"])
def test_unrelated_or_wrong_action_does_not_release(live, text):
    conn, _, _, tid, submit = live
    submit(text.format(task=tid))
    before = fixtures.written(conn, tid)
    out = tool.apply({"task_id": tid, "runs": 10})
    assert not out["ok"], out
    assert kb.get_task(conn, tid).status == "triage"
    assert fixtures.written(conn, tid) == before


@pytest.mark.parametrize("change", ["origin", "bot", "expired", "wrong_owner", "stale", "synthetic", "writer"])
def test_forged_stale_and_nonhuman_authority_is_rejected(live, change):
    conn, agent, lease, tid, submit = live
    def unown():
        conn.execute("UPDATE task_chat_links SET released=1 WHERE task_id=?", (tid,))
        conn.commit()

    {
        "origin": lambda: setattr(agent, "_input_origin", "agent"),
        "bot": lambda: setattr(agent, "_turn_author", {"is_bot": True}),
        "expired": lease.stop_refresher,
        "wrong_owner": unown,
        "stale": lambda: submit(f"release {tid}", at=legacy._newest_stop(conn, tid)["created_at"]),
        "synthetic": lambda: submit(f"release {tid}", kind="kanban_notice"),
        "writer": lambda: None,
    }[change]()
    out = tool.apply({"task_id": tid, **({"writer": "human"} if change == "writer" else {})})
    assert not out["ok"], out
    assert kb.get_task(conn, tid).status == "triage"


def test_explicit_amount_and_dependencies_preserved(live):
    conn, _, _, tid, submit = live
    parent = kb.create_task(conn, title="unfinished dependency", assignee="default")
    kb.link_tasks(conn, parent, tid)
    submit(f"please release card {tid} with 3 more runs.")
    out = tool.apply({"task_id": tid})
    assert out["ok"] and out["runs"] == 3, out
    assert out["outcome"] == "waiting_on_parents" and kb.get_task(conn, tid).status == "todo"
    assert [p for p, _ in kb.parent_states(conn, tid)] == [parent]
    assert kb.get_task(conn, parent).status != "done"


def test_scope_prepare_keeps_agent_actor_when_allowance_only(live):
    conn, _, _, tid, _ = live
    stop = legacy._newest_stop(conn, tid)
    instruction = owner.capture(conn, tid, renewal.key(stop))
    comment = scope.mandate(conn, tid, session="chat-1")
    p = renewal.prepare(conn, tid, episode=renewal.key(stop), comment_id=comment, reason="owner instruction",
        actor=renewal.Actor("agent", "chat-1", "chat"), allowance_only=True, owner_message=instruction.proof)
    assert p["actor_kind"] == "agent" and p["owner_message"] == instruction.proof
    assert not p["covered_restriction_uids"]


def test_actual_cli_socket_release_and_duplicate(live, monkeypatch):
    from tests.hermes_cli import test_native_owner_release_cli as bridge_helpers
    from tools import origin_cli_bridge as bridge
    from tools.environments.local import build_subprocess_env
    conn, _, _, tid, _ = live
    launch = bridge_helpers.launch(monkeypatch)
    try:
        env = build_subprocess_env(scrub_secrets=True)
        env["PYTHONPATH"] = os.getcwd()
        env[bridge.ENV_KEY] = launch.locator
        command = [sys.executable, "-m", "hermes_cli.main", "kanban", "release", tid, "--owner-message", "--json"]
        first = subprocess.run(command, env=env, pass_fds=(launch.child_fd,), capture_output=True,
                               text=True, timeout=30, check=False)
        assert first.returncode == 0, (first.stdout, first.stderr)
        receipt = json.loads(first.stdout)["release_receipt"]

        assert receipt["actor_kind"] == "agent"
        again = subprocess.run(command, env=env, pass_fds=(launch.child_fd,), capture_output=True,
                               text=True, timeout=30, check=False)
        assert again.returncode == 0, (again.stdout, again.stderr)
        assert json.loads(again.stdout)["release_receipt"] == receipt
        assert kb.get_task(conn, tid).status == "ready"
        reports = launch.retire()
        assert len(reports) == 2
        assert all(r["outcome"] == "applied" and r["task_id"] == tid and r["intent_uid"] for r in reports)
    finally:
        bridge_helpers.close(launch)


def test_cli_post_commit_failure_is_unknown_not_no_commit(live, monkeypatch):
    from tests.hermes_cli import test_native_owner_release_cli as bridge_helpers
    from tools import origin_cli_bridge as bridge
    from tools.environments.local import build_subprocess_env
    conn, _, _, tid, _ = live

    def fail_after_commit(*args):
        raise RuntimeError("injected after deciding transaction")

    monkeypatch.setattr(legacy, "_close_decisions", fail_after_commit)
    launch = bridge_helpers.launch(monkeypatch)
    try:
        env = build_subprocess_env(scrub_secrets=True)
        env["PYTHONPATH"] = os.getcwd()
        env[bridge.ENV_KEY] = launch.locator
        result = subprocess.run([sys.executable, "-m", "hermes_cli.main", "kanban", "release", tid,
            "--owner-message", "--json"], env=env, pass_fds=(launch.child_fd,), capture_output=True,
            text=True, timeout=30, check=False)
        assert kb.get_task(conn, tid).status == "ready"
        assert legacy._release_event(conn, tid)
        assert json.loads(result.stdout)["outcome"] == "outcome_unknown"
        report, = launch.retire()
        assert report["outcome"] == "outcome_unknown" and report["task_id"] == tid and report["intent_uid"]
    finally:
        bridge_helpers.close(launch)


@pytest.mark.parametrize("cause", ["capability_unavailable", "decision_pending", "unknown", 7])
def test_nonbudget_cause_is_not_an_ordinary_stop(live, cause):
    conn, _, _, tid, submit = live
    with kb.write_txn(conn):
        kb._append_event(conn, tid, "spend_budget_triaged", {"cause": cause,
            "reason": "needs credential and physical security key", "accounting_boundary": False})
    submit(f"release {tid}")
    before = fixtures.written(conn, tid)
    out = tool.apply({"task_id": tid})
    assert not out["ok"] and "nonadministrative_stop" in out["message"], out
    assert kb.get_task(conn, tid).status == "triage" and fixtures.written(conn, tid) == before


@pytest.mark.parametrize("entry", ["tool", "cli"])
@pytest.mark.parametrize("cause,stop_on,allowed", [
    ("capability_unavailable", "needs_david_physically", False),
    ("decision_pending", "needs_david_physically", False),
    ("scope_stopped", "needs_david_physically", False),
    ("scope_stopped", "run_budget", True),
    ("scope_stopped", "owner_instruction", True),
])
def test_existing_episode_retention_uses_real_producer(live, monkeypatch, cause, stop_on, allowed, entry):
    from types import SimpleNamespace
    from hermes_cli import kanban_retain as retain
    from hermes_cli.kanban_db_sync import uuid7, apply_sync_schema_steps
    conn, _, _, tid, submit = live
    apply_sync_schema_steps(conn)
    uid = uuid7()
    with kb.write_txn(conn):
        rid = conn.execute("INSERT INTO task_runs(uid,task_id,status,started_at) VALUES (?,?,'running',1)",
                           (uid, tid)).lastrowid
        conn.execute("UPDATE tasks SET current_run_id=? WHERE id=?", (rid, tid))
    actor = SimpleNamespace(task=tid, run_uid=uid)
    monkeypatch.setattr(retain.actors, "current_actor", lambda c: actor)
    monkeypatch.setattr(retain.decision, "safe_ensure_producer", lambda *a: None)
    result = retain._local(conn, actor, {
        "summary": f"[stop_on={stop_on}] retained executor scope",
        "reason": cause, "next_step": "Owner resolves the retained condition",
        "release_condition": "Condition resolved", "evidence": ["fixture"]})
    assert result["terminal_for_run"]
    submit(f"release {tid}")
    before = fixtures.written(conn, tid)
    if entry == "tool":
        out = tool.apply({"task_id": tid})
    else:
        from tests.hermes_cli import test_native_owner_release_cli as bridge_helpers
        from tools import origin_cli_bridge as bridge
        from tools.environments.local import build_subprocess_env
        launch = bridge_helpers.launch(monkeypatch)
        try:
            env = build_subprocess_env(scrub_secrets=True)
            env["PYTHONPATH"] = os.getcwd()
            env[bridge.ENV_KEY] = launch.locator
            reply = subprocess.run([sys.executable, "-m", "hermes_cli.main", "kanban", "release", tid,
                "--owner-message", "--json"], env=env, pass_fds=(launch.child_fd,), capture_output=True,
                text=True, timeout=30, check=False)
            out = json.loads(reply.stdout)
            assert reply.returncode == (0 if allowed else 2), (reply.stdout, reply.stderr)
        finally:
            bridge_helpers.close(launch)
    assert out["ok"] == allowed, out
    if not allowed:
        assert "nonadministrative_stop" in out["message"], out
        assert kb.get_task(conn, tid).status == "triage"
        assert fixtures.written(conn, tid) == before
    else:
        assert kb.get_task(conn, tid).status == "ready" and out["runs"] == 10


@pytest.mark.parametrize("cause", ["unknown", None, 7, "capability_unavailable"])
@pytest.mark.parametrize("current", [True, False])
def test_retained_disposition_is_bound_to_exact_episode(live, cause, current):
    conn, _, _, tid, submit = live
    episode = renewal.key(legacy._newest_stop(conn, tid))
    with kb.write_txn(conn):
        kb._append_event(conn, tid, "decision_retained", {
            "episode_uid": episode,
            "disposition": {"reason": cause, "summary": "[stop_on=run_budget] not authority"}})
        if not current:
            kb._append_event(conn, tid, "spend_budget_triaged", {"reason": "Spend budget: later episode"})
    submit(f"release {tid}")
    out = tool.apply({"task_id": tid})
    assert out["ok"] == (not current), out
    assert kb.get_task(conn, tid).status == ("triage" if current else "ready")


def test_captured_instruction_revoked_by_new_user_input(live):
    conn, _, _, tid, submit = live
    stop = legacy._newest_stop(conn, tid)
    instruction = owner.capture(conn, tid, renewal.key(stop))
    submit("Do not release anything")
    with pytest.raises(ValueError, match="live input changed"):
        instruction.checked(conn, tid, renewal.key(stop), 10)


@pytest.mark.parametrize("kind,allowed", [("run_budget", True), ("owner_instruction", True),
    ("same_error_three_times", True), ("needs_david_physically", False),
    ("provider_safety_refusal", False), ("execution_restricted", False), ("card_safety_exclusion", False), ("unknown", False)])
def test_actual_scope_stop_shape_is_classified(live, kind, allowed):
    conn, _, _, tid, submit = live
    kb._append_event(conn, tid, "spend_budget_triaged", {"cause": "scope_stopped",
        "reason": f"[stop_on={kind}] scope stopped", "accounting_boundary": False})
    conn.commit()
    submit(f"release {tid}")
    out = tool.apply({"task_id": tid})
    assert out["ok"] == allowed, out
    if allowed:
        assert out["scope_renewed"] and kb.get_task(conn, tid).status == "ready"
    else:
        assert "nonadministrative_stop" in out["message"]
        assert kb.get_task(conn, tid).status == "triage"


@pytest.mark.parametrize("hold,expected", [("safety", "safety_restricted"), ("containment", "containment_hold")])
def test_safety_and_containment_stay_precisely_held(live, monkeypatch, hold, expected):
    conn, _, _, tid, _ = live
    if hold == "safety":
        kb._append_event(conn, tid, "decision_hold_restricted", {"cause": "safety_refusal",
            "episode": renewal.key(legacy._newest_stop(conn, tid))})
        conn.commit()
    else:
        monkeypatch.setattr("hermes_cli.kanban_containment_guard.pending", lambda *a, **kw: True)
    before = fixtures.written(conn, tid)
    out = tool.apply({"task_id": tid})
    assert not out["ok"] and out["refusal"] == expected, out
    assert fixtures.written(conn, tid) == before


def test_new_physical_request_fences_the_deciding_transaction(live, monkeypatch):
    conn, _, _, tid, _ = live
    real = legacy._mandate_and_budget

    def interleave(c, out, s):
        real(c, out, s)
        c.execute("UPDATE tasks SET human_request=? WHERE id=?", ('{"action":"insert security key"}', tid))
        c.commit()

    monkeypatch.setattr(legacy, "_mandate_and_budget", interleave)
    out = tool.apply({"task_id": tid})
    assert not out["ok"] and "human_action_required" in out["message"], out
    assert kb.get_task(conn, tid).status == "triage"


def test_successor_episode_cannot_reuse_message_even_inside_one_clock_second(live, monkeypatch):
    conn, _, _, tid, submit = live
    # Both deciding transactions and the human input share a fixed clock second;
    # otherwise a slow run can cross a second and hit the earlier timestamp guard.
    now = int(time.time()) + 0.25
    monkeypatch.setattr(time, "time", lambda: now)
    submit(f"release {tid}", at=now)
    out = tool.apply({"task_id": tid})
    assert out["ok"], out
    # Tie the successor to the release second, not the initial stop second:
    # fixture setup/release can legitimately cross a wall-clock boundary.
    release_second = conn.execute("SELECT MAX(created_at) FROM task_events WHERE task_id=?", (tid,)).fetchone()[0]
    with kb.write_txn(conn):
        conn.execute("UPDATE tasks SET status='triage' WHERE id=?", (tid,))
        kb._append_event(conn, tid, "spend_budget_triaged", {"reason": "new stop"})
        conn.execute("UPDATE task_events SET created_at=? WHERE id=(SELECT MAX(id) FROM task_events WHERE task_id=?)",
                     (release_second, tid))
    again = tool.apply({"task_id": tid})
    assert not again["ok"] and "owner_instruction_replayed" in again["message"], again
    assert kb.get_task(conn, tid).status == "triage"


@pytest.mark.parametrize("kind", ["run_budget", "needs_david_physically", "unknown"])
def test_scope_annotation_uses_only_its_own_terminal_receipt(live, kind):
    conn, _, _, tid, _ = live
    episode = renewal.key(legacy._newest_stop(conn, tid))
    with kb.write_txn(conn):
        run = conn.execute("INSERT INTO task_runs(task_id,status,outcome,started_at,ended_at) VALUES (?,'retained','retained',1,2)", (tid,)).lastrowid
        kb._append_event(conn, tid, "decision_hold_restricted", {"cause": "scope_stopped", "episode": episode}, run_id=run)
        kb._append_event(conn, tid, "decision_retained", {"episode_uid": episode,
            "disposition": {"reason": "scope_stopped", "summary": f"[stop_on={kind}] stopped"}}, run_id=run)
    out = tool.apply({"task_id": tid})
    assert out["ok"] == (kind == "run_budget"), out
    if kind != "run_budget":
        assert "nonadministrative_stop" in out["message"]


@pytest.mark.parametrize("form", ["Release @task:default@hub/{task}", "release @task:default/{task}",
                                  "Release @task:default@hub-ec2/{task}."])
def test_typed_task_link_form_is_the_owner_instruction(live, form):
    """David types the chat's own @task link; it names exactly one card, so it is the same directive."""
    conn, _, _, tid, submit = live
    submit(form.format(task=tid))
    out = json.loads(tool.handle({"task_id": tid}))
    assert out["ok"], out
    assert kb.get_task(conn, tid).status == "ready"


@pytest.mark.parametrize("form", ["see @task:default@hub/{task}", "release @task:default@hub/{task} now please",
                                  "release @task:default@hub/t_0123456789abcdef"])
def test_link_mentions_and_other_cards_do_not_release(live, form):
    conn, _, _, tid, submit = live
    submit(form.format(task=tid))
    before = fixtures.written(conn, tid)
    assert not tool.apply({"task_id": tid, "runs": 10})["ok"]
    assert kb.get_task(conn, tid).status == "triage" and fixtures.written(conn, tid) == before


def _stored_ask(conn, tid, ask):
    with kb.write_txn(conn):
        conn.execute("UPDATE tasks SET human_request=? WHERE id=?", (json.dumps(ask), tid))


def test_typed_release_answers_the_homes_own_release_offer(live):
    """The stranded sweep's Release/Don't ask IS the release question: a typed release answers it."""
    conn, _, _, tid, _ = live
    offer = legacy.offer(conn, tid)
    ask = {"action": "Release it? Unblock = resume; archive = stay stopped.", "release_target": offer}
    _stored_ask(conn, tid, ask)
    fixtures.filed(conn, tid, ask)
    out = json.loads(tool.handle({"task_id": tid}))
    assert out["ok"], out
    assert kb.get_task(conn, tid).status == "ready"


@pytest.mark.parametrize("variant", ["unfiled", "other_episode", "no_stamp"])
def test_other_asks_still_hold_the_card(live, variant):
    conn, _, _, tid, _ = live
    offer = legacy.offer(conn, tid)
    ask = {"action": "Insert the security key.", "release_target": offer}
    if variant == "other_episode":
        ask["release_target"] = {**offer, "episode": "another-stop"}
    if variant == "no_stamp":
        ask.pop("release_target")
    _stored_ask(conn, tid, ask)
    if variant != "unfiled":
        fixtures.filed(conn, tid, {"release_target": ask.get("release_target")})
    before = fixtures.written(conn, tid)
    out = tool.apply({"task_id": tid})
    assert not out["ok"] and "human_action_required" in out["message"], out
    assert kb.get_task(conn, tid).status == "triage" and fixtures.written(conn, tid) == before


def _filed_by_real_writer(conn, tid, how, prior_kind=None):
    """File the Release offer through the home's real writers, which stamp block_kind='needs_input'."""
    from hermes_cli import kanban_release_offer as offers, kanban_stranded_park as stranded
    if prior_kind:
        with kb.write_txn(conn):
            conn.execute("UPDATE tasks SET block_kind=? WHERE id=?", (prior_kind, tid))
    if how == "offer":
        done = offers._file(conn, tid, code=None, gateway="hub")
        assert not isinstance(done, Exception) and done["outcome"] == "offered", done
    else:
        row = dict(conn.execute("SELECT * FROM tasks WHERE id=?", (tid,)).fetchone())
        assert stranded._escalate(conn, row, None, now=9999999999, age=999999, defer=0, desk=None,
                                  contained=False, human_only="allowance_exhausted")
    kind = conn.execute("SELECT block_kind FROM tasks WHERE id=?", (tid,)).fetchone()[0]
    assert kind == ("needs_input" if how == "offer" or prior_kind else None), kind
    assert conn.execute("SELECT human_request FROM tasks WHERE id=?", (tid,)).fetchone()[0]


@pytest.mark.parametrize("how,prior", [("offer", None), ("offer", "dependency"), ("sweep", None),
                                       ("sweep", "dependency"), ("sweep", "transient")])
def test_offer_filed_by_the_real_writers_is_released_by_typed_release(live, how, prior):
    conn, _, _, tid, _ = live
    _filed_by_real_writer(conn, tid, how, prior)
    out = json.loads(tool.handle({"task_id": tid}))
    assert out["ok"], out
    assert kb.get_task(conn, tid).status == "ready"


@pytest.mark.parametrize("variant", ["capability", "digest_mismatch", "agent_ask_needs_input", "bare_needs_input"])
def test_needs_input_kind_alone_never_releases(live, variant):
    conn, _, _, tid, _ = live
    if variant == "bare_needs_input":
        with kb.write_txn(conn):
            conn.execute("UPDATE tasks SET block_kind='needs_input' WHERE id=?", (tid,))
    elif variant == "agent_ask_needs_input":
        _stored_ask(conn, tid, {"action": "Insert the security key."})
        with kb.write_txn(conn):
            conn.execute("UPDATE tasks SET block_kind='needs_input' WHERE id=?", (tid,))
    else:
        _filed_by_real_writer(conn, tid, "offer")
        with kb.write_txn(conn):
            if variant == "capability":
                conn.execute("UPDATE tasks SET block_kind='capability' WHERE id=?", (tid,))
            else:  # the stored ask is rewritten after the home filed it: its recorded digest no longer matches
                ask = json.loads(conn.execute("SELECT human_request FROM tasks WHERE id=?", (tid,)).fetchone()[0])
                ask["action"] += " Also wire the money."
                conn.execute("UPDATE tasks SET human_request=? WHERE id=?", (json.dumps(ask), tid))
    before = fixtures.written(conn, tid)
    out = tool.apply({"task_id": tid})
    assert not out["ok"] and "human_action_required" in out["message"], out
    assert kb.get_task(conn, tid).status == "triage" and fixtures.written(conn, tid) == before
