"""Composed owner release with a REAL historical operator comment in the acknowledged inventory.

An enrolled CALLER gateway (own SQLite replica, own bearer key) files a real supervisor ``operator`` comment call
on a HOME-owned stopped card: ``kanban_supervisor_requests.submit/drain`` -> real ``Hub`` HTTP -> wrangler Board DO
-> HOME ``drain``/``apply_incoming`` (writes the comment with the CALLER's ``origin_gateway`` plus the genuine
``operator_call_commented``/``operator_call_result`` events) -> HOME push (the Board stamps the PUBLISHER, HOME, as
canonical origin) -> caller drain finishes. Nothing here synthesises a comment, marker, result, certificate or
origin: the local-caller vs canonical-HOME origin difference is produced by the real producer and transport.

Seams replaced (contextual identity / replica opening only, never a response or certificate): ``ksc.load_identity``,
``kanban_origin.gateway_names``, ``kox._replica`` (a party's SQLite file is its own replica, as in the existing
composed HOME tick), ``kox._evidence`` (the party's REAL ``Hub.row_evidence`` over HTTP) and ``kox._board_slug``.

Then the existing composed chain runs unchanged: native CLI -> socket -> native parent -> real ``Hub`` -> DO ->
HOME queue/consume/``final_home.process`` (new ``provenance.collect``/bind/seen gates) -> DO final application ->
materialize -> native result -> distinct executor replica.

Needs the same DISPOSABLE local wrangler as ``test_owner_release_composed.py`` (never a live Board)::

    HERMES_COMPOSED_BOARD_URL=http://127.0.0.1:8794 HERMES_COMPOSED_REQUIRED=1 \\
        bash scripts/run_tests.sh -j 1 tests/hermes_cli/test_owner_release_composed_operator.py

One per-file worker, never concurrent with the other composed files (exact enrolled gateway names rotate keys).
Fixture dependencies reused by alias: ``turn``, ``server``, ``origin``, ``parties`` (+ the new ``caller`` here).
"""
from __future__ import annotations

import contextlib
import json
import logging
import uuid

import pytest

from hermes_cli import kanban_db as kb, kanban_db_connect as kbc, kanban_db_sync as sync, kanban_origin
from hermes_cli import kanban_operator_call as kox
from hermes_cli import kanban_release_comment_provenance as provenance
from hermes_cli import kanban_release_final as final
from hermes_cli import kanban_supervisor_requests as ksr
from tests.hermes_cli import test_owner_release_composed as composed
from tests.hermes_cli import test_owner_release_composed_controls as controls
from tests.tools import test_kanban_worker_created_chats as chats

ksc = composed.ksc
BOARD = composed.BOARD
turn = composed.turn
server = composed.server
origin = composed.origin
parties = composed.parties


@pytest.fixture
def caller(server, tmp_path):
    """A distinct enrolled worker gateway (its own key and SQLite replica), the operator caller."""
    party = composed.Party("worker-a2", tmp_path, primary=True)
    try:
        yield party
    finally:
        party.close()


@contextlib.contextmanager
def acting(party, monkeypatch):
    """Run as one gateway: contextual identity + its own replica + its REAL Board evidence reads only."""
    @contextlib.contextmanager
    def replica(_conn):
        yield party.conn

    with monkeypatch.context() as scoped:
        for name in ("HERMES_KANBAN_TASK", "HERMES_KANBAN_RUN_ID", "HERMES_DELEGATED_CHILD_CONTEXT", "HERMES_SESSION_ID"):
            scoped.delenv(name, raising=False)
        scoped.setattr(ksc, "load_identity", lambda *a, **k: party.ident)
        scoped.setattr(kanban_origin, "gateway_names", lambda: (party.name, {party.name}))
        scoped.setattr(kox, "_replica", replica)
        scoped.setattr(kox, "_evidence", lambda board, uid: party.hub.row_evidence(board, "task_events", uid))
        scoped.setattr(kox, "_board_slug", lambda conn: BOARD)
        kox._MARK.clear()
        kox._PERSISTED.clear()
        yield


def _push(party):
    pushed = ksc.push(party.conn, party.hub, BOARD, party.name, primary=True)
    assert pushed.rejected == 0, pushed


def _caller_run(caller, monkeypatch):
    """The caller's own live card+run, leased by the REAL Board (same shape as ``composed._home_stop``)."""
    with acting(caller, monkeypatch):
        task = kb.create_task(caller.conn, title="operator caller", assignee="default")
        _push(caller)
        with kbc.write_txn(caller.conn):
            rid = caller.conn.execute("INSERT INTO task_runs (task_id, profile, status, started_at) VALUES (?, 'default', 'running', 1)",
                                      (task,)).lastrowid
            caller.conn.execute("UPDATE tasks SET status='running', current_run_id=? WHERE id=?", (rid, task))
            caller.conn.execute("DELETE FROM kanban_sync_outbox")
        run_uid = sync.run_uid(caller.conn, rid)
        grant = caller.hub.leases(BOARD, {"action": "grant", "task": task, "run_uid": run_uid, "ttl_s": 600})
        assert grant["status"] == "applied", grant
        caller.pull()
        with kbc.write_txn(caller.conn):  # local worker view of its own live run, never pushed
            caller.conn.execute("UPDATE tasks SET status='running', current_run_id=? WHERE id=?", (rid, task))
            caller.conn.execute("DELETE FROM kanban_sync_outbox")
    return task, rid, run_uid


def operator_comment(home, caller, task, text, monkeypatch):
    """Real operator producer: caller submit/drain -> Board -> HOME drain -> Board -> caller drain."""
    caller.resync()  # the caller replica must hold HOME's target card (preflight reads created_on there)
    ctask, rid, _run_uid = _caller_run(caller, monkeypatch)
    home.pull()
    with acting(caller, monkeypatch):
        out = ksr.submit(caller.conn, env_task=ctask, env_run=str(rid),
                         ops=[{"op": "operator", "action": "comment", "task_id": task, "text": text}])
        assert out["status"] == "pending" and out["ops"][0]["verdict"] == "supervisor", out
        ksr.drain(caller.conn, incoming=False)  # forwards: appends the operator_call_requested event
        _push(caller)
    request = ksr.get_request(caller.conn, out["request_id"])
    assert request["status"] == "accepted", request
    marker = None
    for _ in range(8):  # HOME also scans unrelated stale requests on the reused disposable Board
        home.pull()
        with acting(home, monkeypatch):
            ksr.drain(home.conn)  # real HOME apply_incoming: writes comment + marker + result locally
            _push(home)
        marker = home.conn.execute("SELECT payload FROM task_events WHERE task_id=? AND kind=?",
                                   (task, kox.COMMENT_MARK)).fetchone()
        if marker:
            break
    assert marker, "HOME never executed the operator call"
    for _ in range(4):
        caller.pull()
        with acting(caller, monkeypatch):
            ksr.drain(caller.conn, incoming=False)  # polls the REAL canonical result
        request = ksr.get_request(caller.conn, out["request_id"])
        if request["status"] != "accepted":
            break
    assert request["status"] == "done" and request["result"][0]["outcome"] == "applied", request
    author = f"{caller.name}/{ctask}"
    local = home.conn.execute("SELECT id, uid, origin_gateway, author, body FROM task_comments WHERE task_id=? AND author=?",
                              (task, author)).fetchall()
    assert len(local) == 1, [tuple(r) for r in local]
    row = local[0]
    assert row["uid"] and row["body"] == text.strip()
    # The REAL producer wrote the caller as local origin; the REAL Board stamped the publisher (HOME) canonical.
    assert row["origin_gateway"] == caller.name != home.name
    canonical = home.hub.row_evidence(BOARD, "task_comments", row["uid"])["row"]
    assert canonical["origin_gateway"] == home.name and canonical["body"] == text.strip(), canonical
    kinds = sorted(r[0] for r in home.conn.execute(
        "SELECT kind FROM task_events WHERE task_id=? AND kind IN (?,?)", (task, kox.COMMENT_MARK, kox.RESULT_KIND)))
    assert kinds == sorted([kox.COMMENT_MARK, kox.RESULT_KIND]), kinds
    return {"comment_uid": row["uid"], "comment_id": row["id"], "caller": caller.name, "caller_task": ctask,
            "request_id": out["request_id"]}


def use_operator_seeds(monkeypatch, home_caller, text):
    """Wrap the existing composed seeds: the operator comment lands AFTER the stop, BEFORE the first read."""
    info = {}
    scoped = composed.seed_stopped_task
    stacked = composed.seed_stacked_task

    def stopped(home, origin_ident, session):
        task, episode = scoped(home, origin_ident, session)
        info.update(operator_comment(home, home_caller, task, text, monkeypatch))
        return task, episode

    def stacked_seed(home, origin_ident, session):
        task, current, old = stacked(home, origin_ident, session)
        info.update(operator_comment(home, home_caller, task, text, monkeypatch))
        return task, current, old

    monkeypatch.setattr(composed, "seed_stopped_task", stopped)
    monkeypatch.setattr(composed, "seed_stacked_task", stacked_seed)
    return info


def spy_collect(monkeypatch, after=None):
    """Record every real ``provenance.collect`` outcome; ``after`` runs once, right after the first real observation."""
    real = provenance.collect
    record = {"calls": [], "fired": False}

    def collect(conn, hub, proof, delivery):
        try:
            result = real(conn, hub, proof, delivery)
        except (ValueError, ksc.HubError) as exc:
            record["calls"].append(("error", str(exc)))
            raise
        record["calls"].append(("observed" if result is not None else "strict", None))
        if result is not None and after is not None and not record["fired"]:
            record["fired"] = True
            after(proof)
        return result

    monkeypatch.setattr(provenance, "collect", collect)
    return record


def _v2(monkeypatch):
    capability = ksc.Hub.decision_retain_capability
    monkeypatch.setattr(ksc.Hub, "decision_retain_capability",
                        lambda self, board: {**capability(self, board), "owner_release_application": 2})


@pytest.mark.parametrize("version", ["v1-signed", "v2-ordinary"])
@pytest.mark.parametrize("stacked", [False, True], ids=["scope-only", "selected-historical-capability"])
def test_real_operator_comment_releases_through_native_do_home_executor(origin, parties, caller, monkeypatch, stacked, version):
    v2 = version == "v2-ordinary"
    if v2:
        _v2(monkeypatch)
        monkeypatch.setattr(composed, "install_allowance", lambda *a: pytest.fail("ordinary path called the signer"))
    else:
        # Deliberate legacy-advertisement control; the real current Board also
        # advertises v2. Keep the signed v1 producer exercised, not mislabeled.
        capability = ksc.Hub.decision_retain_capability
        monkeypatch.setattr(ksc.Hub, "decision_retain_capability",
                            lambda self, board: {**capability(self, board), "owner_release_application": 1})
    info = use_operator_seeds(monkeypatch, caller, "Operator note delivered from another gateway")
    spy = spy_collect(monkeypatch)
    home, executor, native, task, episode, intent_uid, old = composed.authorize_and_drive_home(
        origin, parties, monkeypatch, stacked=stacked, governed=not v2)
    # The NEW provenance branch ran (not strict equality) against the real caller-origin difference.
    assert ("observed", None) in spy["calls"], spy["calls"]
    assert not [c for c in spy["calls"] if c[0] == "error"], spy["calls"]
    assert [r["episode"] for r in composed.release_receipts(home, task)] == ([old] if old else []) + [episode]
    # No origin normalisation: local keeps the caller; canonical (frozen) comment is HOME-published.
    local = home.conn.execute("SELECT origin_gateway FROM task_comments WHERE uid=?", (info["comment_uid"],)).fetchone()
    assert local["origin_gateway"] == info["caller"] != home.name
    canonical = {c["uid"]: c for c in home.hub.owner_release_consumption(BOARD, intent_uid)["consume"]["seen_comments"]}
    assert canonical[info["comment_uid"]]["origin_gateway"] == home.name
    certificate = home.hub.owner_release_application(BOARD, intent_uid)
    assert certificate["version"] == (2 if v2 else 1)
    extra = ("--capability-episode", old) if old else ()
    done = composed.release_cli(native, task, episode, *extra)
    assert done.returncode == 0, (done.stdout, done.stderr)
    assert json.loads(done.stdout)["release_stage"] == "applied"
    executor.resync()
    from hermes_cli import kanban_release_executor as executor_reader, kanban_spend_decision as decision
    assert executor_reader.verified_application(executor.conn, intent_uid) is not None
    assert not decision.execution_restricted(executor.conn, task)
    # Saved/APPLIED replay: no new collection, no duplicate events, identical certificate.
    calls, before = len(spy["calls"]), composed.event_inventory(home, task)
    composed.home_tick(home, monkeypatch, rounds=3)
    assert len(spy["calls"]) == calls
    assert composed.event_inventory(home, task) == before
    assert home.hub.owner_release_application(BOARD, intent_uid) == certificate


def _canonical_mutation(home, task, info, mode):
    def mutate(_proof):
        if mode == "edit":
            controls.put(home, "task_comments", info["comment_uid"], {"body": "Edited on the Board after HOME observed it"})
        elif mode == "add":
            controls.put(home, "task_comments", "late-" + uuid.uuid4().hex,
                         {"task_id": task, "author": "fixture", "body": "Added after HOME observed it", "created_at": 1001})
        else:
            raise AssertionError(f"unsupported canonical fixture mutation: {mode}")
    return mutate


def _publish(native, task, episode, *extra):
    first = composed.release_cli(native, task, episode, *extra)
    assert first.returncode == 0, (first.stdout, first.stderr)
    nonce = json.loads(first.stdout)["release_read"]["nonce"]
    ack = composed.release_cli(native, task, episode, "--seen-release", nonce, *extra)
    assert ack.returncode == 0, (ack.stdout, ack.stderr)
    value = json.loads(ack.stdout)
    assert value["publication_stage"] == "published", value
    return value["intent_uid"]


def _seed_operator_stacked(origin, parties, caller, monkeypatch):
    home, executor = parties
    ident, native = origin
    task, episode, old = composed.seed_stacked_task(home, ident, chats.CHAT)
    info = operator_comment(home, caller, task, "Operator note delivered from another gateway", monkeypatch)
    intent_uid = _publish(native, task, episode, "--capability-episode", old)
    home.resync()
    return home, executor, native, task, episode, old, info, intent_uid


@pytest.mark.parametrize("mode", ["edit", "add"])
def test_canonical_comment_change_after_observation_refuses_before_effects(origin, parties, caller, monkeypatch, caplog, mode):
    _v2(monkeypatch)
    monkeypatch.setattr(composed, "install_allowance", lambda *a: pytest.fail("ordinary path called the signer"))
    home, executor, _native, task, _episode, _old, info, intent_uid = _seed_operator_stacked(origin, parties, caller, monkeypatch)
    before = []
    mutation = _canonical_mutation(home, task, info, mode)

    def after_observation(proof):
        # Consumption legitimately appends scope_renewed before final assembly.
        # Freeze the no-application cut after that genuine private receipt.
        before.extend(composed.event_inventory(home, task))
        mutation(proof)

    spy = spy_collect(monkeypatch, after=after_observation)
    replies = []
    actual_ops = ksc.Hub.ops

    def observe_ops(hub, board, ops, *args, **kwargs):
        result = actual_ops(hub, board, ops, *args, **kwargs)
        if any(op.get("op") == "apply_owner_release" and op.get("intent_uid") == intent_uid for op in ops):
            replies.extend(result["results"])
        return result

    monkeypatch.setattr(ksc.Hub, "ops", observe_ops)
    caplog.set_level(logging.INFO)
    for _ in range(80):
        composed.home_tick(home, monkeypatch)
        if spy["fired"] and replies:
            break
    assert spy["fired"], spy["calls"]  # the real observation ran, THEN the canonical comment changed
    assert replies and all(r["status"] == "rejected" for r in replies), replies
    assert {r["reason"] for r in replies} == {"owner_release_read_first"}, replies
    wire = final.saved(home.conn, intent_uid)
    assert wire is not None  # exact frozen operation retained, never re-minted
    # Replay of the saved wire never re-observes and never applies.
    calls = len(spy["calls"])
    composed.home_tick(home, monkeypatch, rounds=3)
    assert len(spy["calls"]) == calls
    assert final.saved(home.conn, intent_uid) == wire
    assert not composed.applied(home, intent_uid)
    assert not composed.release_receipts(home, task)
    assert composed.event_inventory(home, task) == before
    assert home.hub.owner_release_evidence(BOARD, intent_uid)["state"] == "consumed"
    with pytest.raises(ksc.HubError):
        home.hub.owner_release_application(BOARD, intent_uid)
    executor.resync()
    from hermes_cli import kanban_spend_decision as decision
    assert decision.execution_restricted(executor.conn, task)
    assert any("remains held" in r.getMessage() for r in caplog.records)


def test_canonical_comment_delete_is_rejected_by_real_ingress_without_masking_release(origin, parties, caller, monkeypatch):
    _v2(monkeypatch)
    info = use_operator_seeds(monkeypatch, caller, "Genuine historical operator note")
    home, _ = parties

    def attempt_delete(proof):
        uid = info["comment_uid"]
        before = home.hub.row_evidence(BOARD, "task_comments", uid)
        result = home.hub.ops(BOARD, [{"client_op_id": str(uuid.uuid4()), "op": "delete",
            "table": "task_comments", "uid": uid, "hlc": composed.stamp(home.name)}])["results"][0]
        assert result["status"] == "rejected", result
        assert result["detail"] == "task_comments rows leave only with their task", result
        assert home.hub.row_evidence(BOARD, "task_comments", uid) == before
        assert proof["intent"]["task_id"] == before["row"]["task_id"]

    spy = spy_collect(monkeypatch, after=attempt_delete)
    _, executor, _, task, _, intent_uid, _ = composed.authorize_and_drive_home(
        origin, parties, monkeypatch, stacked=True, governed=False)
    assert spy["fired"] and composed.applied(home, intent_uid)
    executor.resync()
    from hermes_cli import kanban_release_executor as reader, kanban_spend_decision as decision
    assert reader.verified_application(executor.conn, intent_uid) is not None
    assert not decision.execution_restricted(executor.conn, task)


def test_local_marker_drift_between_observation_and_writer_refuses(origin, parties, caller, monkeypatch, caplog):
    _v2(monkeypatch)
    monkeypatch.setattr(composed, "install_allowance", lambda *a: pytest.fail("ordinary path called the signer"))
    home, _executor, _native, task, _episode, _old, _info, intent_uid = _seed_operator_stacked(origin, parties, caller, monkeypatch)

    def tamper(_proof):  # a LOCAL provenance edit after observation, before HOME's unique writer
        with kbc.write_txn(home.conn):
            home.conn.execute("UPDATE task_events SET payload=json_set(payload,'$.tampered',1) WHERE task_id=? AND kind=?",
                              (task, kox.COMMENT_MARK))
            home.conn.execute("DELETE FROM kanban_sync_outbox")

    spy = spy_collect(monkeypatch, after=tamper)
    caplog.set_level(logging.INFO)
    for _ in range(80):
        composed.home_tick(home, monkeypatch)
        if spy["fired"]:
            break
    assert spy["fired"], spy["calls"]
    # Immediately after the drift: nothing prepared, saved, sent or applied.
    assert final.saved(home.conn, intent_uid) is None
    assert not composed.applied(home, intent_uid)
    assert not composed.release_receipts(home, task)
    assert home.hub.owner_release_evidence(BOARD, intent_uid)["state"] == "consumed"
    with pytest.raises(ksc.HubError):
        home.hub.owner_release_application(BOARD, intent_uid)
    assert any("remains held" in r.getMessage() for r in caplog.records)


def test_saved_prepared_operator_proposal_replays_without_new_collection(origin, parties, caller, monkeypatch):
    """Crash cut AFTER real trial commit, BEFORE final-wire freeze; replay is historical."""
    _v2(monkeypatch)
    monkeypatch.setattr(composed, "install_allowance", lambda *a: pytest.fail("ordinary path called the signer"))
    home, executor, native, task, episode, old, _info, intent_uid = _seed_operator_stacked(
        origin, parties, caller, monkeypatch)
    spy = spy_collect(monkeypatch)
    actual_freeze = final.freeze
    prepared = []

    def pause_after_prepare(conn, proof, *, delivery_uid, application_version=1, comment_observation=None):
        proposal = final.prepared.prepare(conn, proof, delivery_uid=delivery_uid,
                                         application_version=application_version,
                                         comment_observation=comment_observation)
        assert proposal is not None and proposal["version"] == 2
        prepared.append(proposal)
        raise ValueError("controlled interruption after durable PREPARED, before final wire")

    monkeypatch.setattr(final, "freeze", pause_after_prepare)
    for _ in range(80):
        composed.home_tick(home, monkeypatch)
        if prepared:
            break
    assert prepared and ("observed", None) in spy["calls"]
    assert final.saved(home.conn, intent_uid) is None
    assert not composed.applied(home, intent_uid)
    assert not composed.release_receipts(home, task)
    assert final.prepared.verified_prepared(home.conn, intent_uid) == prepared[0]
    calls = len(spy["calls"])
    monkeypatch.setattr(final, "freeze", actual_freeze)
    monkeypatch.setattr(provenance, "collect", lambda *a, **k: pytest.fail("PREPARED replay recollected historical comments"))
    for _ in range(80):
        composed.home_tick(home, monkeypatch)
        if composed.applied(home, intent_uid):
            break
    assert composed.applied(home, intent_uid)
    assert len(spy["calls"]) == calls
    assert final.prepared.verified_prepared(home.conn, intent_uid) == prepared[0]
    assert final.saved(home.conn, intent_uid)["proposal"] == prepared[0]
    assert [r["episode"] for r in composed.release_receipts(home, task)] == [old, episode]
    certificate = home.hub.owner_release_application(BOARD, intent_uid)
    assert certificate["version"] == 2
    executor.resync()
    from hermes_cli import kanban_release_executor as reader, kanban_spend_decision as decision
    assert reader.verified_application(executor.conn, intent_uid) is not None
    assert not decision.execution_restricted(executor.conn, task)
    done = composed.release_cli(native, task, episode, "--capability-episode", old)
    assert done.returncode == 0, (done.stdout, done.stderr)
    assert json.loads(done.stdout)["release_stage"] == "applied"
