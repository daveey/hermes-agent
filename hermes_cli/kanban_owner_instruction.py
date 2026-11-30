"""Live owning-chat instructions for ordinary release, never a human writer override.

The tool and parent-owned CLI bridge share this admission. Child arguments cannot
supply a session, message or actor. The canonical Board rechecks the frozen action
and mandate writer; no relay/comment text is itself an authorization.
"""
from dataclasses import dataclass
from contextlib import closing
import math
import json
import re


from agent.origin_turn_custody import CapturedOrigin

_PATTERN = re.compile(
    r"(?:please\s+)?release\s+(?:card\s+)?(?:@task:[a-z0-9][a-z0-9_-]*(?:@[A-Za-z0-9][A-Za-z0-9._-]*)?/)?"
    r"(t_[0-9a-f]{8}(?:[0-9a-f]{8})?)"
    r"(?:\s+(?:with\s+)?([1-9][0-9]*)\s+(?:more\s+)?runs)?[.!]?", re.IGNORECASE)


def action(text):
    """A whole explicit directive, not a mention, quotation or embedded example."""
    match = _PATTERN.fullmatch(text.strip()) if isinstance(text, str) else None
    if match is None:
        raise ValueError("owner_instruction_required: newest user message must say 'release <task>' or 'release <task> with N more runs'")
    return match[1], int(match[2]) if match[2] else 10


def validate(proof, *, task, episode, runs, session, stopped_at):
    fields = {"session", "message_id", "at", "directive", "task", "episode", "runs"}
    if (not isinstance(proof, dict) or set(proof) != fields
            or proof["session"] != session or proof["task"] != task
            or proof["episode"] != episode or type(proof["runs"]) is not int or proof["runs"] != runs
            or type(proof["message_id"]) is not int or proof["message_id"] < 1
            or type(proof["at"]) not in (int, float) or not math.isfinite(proof["at"]) or not proof["at"] > stopped_at
            or not isinstance(proof["directive"], str) or len(proof["directive"]) > 500
            or action(proof["directive"]) != (task, runs)):
        raise ValueError("owner_instruction_mismatch: instruction must name this task, current episode and run amount after its stop")


@dataclass(frozen=True)
class Instruction:
    origin: CapturedOrigin
    proof: dict

    def checked(self, conn, task, episode, runs):
        from hermes_cli.kanban_scope_renewal_cli import owning_link
        from hermes_cli import kanban_scope_renewal as renewal
        captured = self.origin.validated()
        qualified = captured["origin"] if captured else None
        if not qualified or owning_link(conn, task, gateway=qualified["gateway"],
                profile=qualified["profile"], session=qualified["session"]) is None:
            raise ValueError("not_scope_authority: live owning-chat custody is required")
        current, newest, directive = _live_user()
        if (current != qualified or newest != (self.proof["message_id"], self.proof["at"])
                or directive != self.proof["directive"]):
            raise ValueError("owner_instruction_stale: live input changed during release")
        from hermes_cli.kanban_release import _newest_stop
        stop = _newest_stop(conn, task)
        if stop is None or renewal.key(stop) != episode:
            raise ValueError("owner_instruction_stale: stop episode changed")
        validate(self.proof, task=task, episode=episode, runs=runs,
                 session=qualified["session"], stopped_at=stop["created_at"])
        from hermes_cli.kanban_release import _payload
        for event in conn.execute("SELECT payload FROM task_events WHERE task_id=? AND kind IN ('stop_released','scope_renewed')", (task,)):
            prior = _payload(event[0]).get("owner_message")
            if (isinstance(prior, dict) and prior.get("session") == self.proof["session"]
                    and prior.get("message_id") == self.proof["message_id"] and prior.get("episode") != episode):
                raise ValueError("owner_instruction_replayed: this user message already released another episode")
        ordinary(conn, task, episode)
        return qualified


def _live_user():
    from agent.origin_turn_custody import origin
    from hermes_cli.kanban_relayed_human import _latest_user_message
    from hermes_constants import get_hermes_home
    from agent.subagent_lifecycle import get_active_subagent_parent
    from tools.process_registry_ownership import current_spawn_scope
    from hermes_cli.sqlite_safe_read import connect_tracked
    agent = get_active_subagent_parent()
    scope = current_spawn_scope()
    qualified = origin()
    if (qualified is None or scope is None
            or (getattr(agent, "_turn_author", None) or {}).get("is_bot")
            or scope.session_id != qualified["session"]):
        raise ValueError("owner_instruction_required: only a live interactive owning chat can release on user instruction")

    from agent.runtime_session_store import RuntimeSessionStore
    store = getattr(agent, '_session_db', None)
    if type(store) is RuntimeSessionStore:
        # Native Desktop execution owns no SQLite reader. Revalidate the actual
        # admitted viewer input over the authenticated owner link, never a
        # worker-provided human flag or a journaled persistence reply.
        observed = store.native_origin_observation(qualified['session'], agent._active_session_turn_lease_holder)
        proof = observed.get('owner_input')
        if (not isinstance(proof, dict) or proof.get('message_uid') != scope.message_uid
                or proof.get('directive') != scope.content):
            raise ValueError('owner_instruction_required: no current authenticated native owner input')
        return qualified, (proof['message_id'], proof['at']), proof['directive']
    from gateway.session_ingress import owner_input_admission
    if owner_input_admission.get() is not None or getattr(agent, '_input_origin', '') != 'human':
        from hermes_state_owner_input import current
        proof = current(qualified['session'])
        if (not isinstance(proof, dict) or proof.get('message_uid') != scope.message_uid
                or proof.get('directive') != scope.content):
            raise ValueError('owner_instruction_required: no live human input')
    path = get_hermes_home() / "state.db"
    newest = _latest_user_message(qualified["session"], str(path))
    if newest is None:
        raise ValueError("owner_instruction_required: no typed user message")
    with closing(connect_tracked(path.absolute().as_uri() + "?mode=ro", tracking_path=path, uri=True)) as state:
        row = state.execute("SELECT content, message_uid FROM messages WHERE id=? AND session_id=? AND role='user'",
                            (newest[0], qualified["session"])).fetchone()
    if row is None or row[1] != scope.message_uid or row[0] != scope.content:
        raise ValueError("owner_instruction_stale: newest durable message differs from live human input")
    return qualified, newest, scope.content


def capture(conn, task, episode, runs=None):
    qualified, newest, directive = _live_user()
    captured = CapturedOrigin(qualified)
    named, amount = action(directive)
    if named != task or (runs is not None and amount != runs):
        raise ValueError("owner_instruction_mismatch: requested task or runs differ from user's directive")
    proof = {"session": qualified["session"], "message_id": newest[0], "at": newest[1],
             "directive": directive, "task": task, "episode": episode, "runs": amount}
    result = Instruction(captured, proof)
    result.checked(conn, task, episode, amount)
    return result


def renew_instruction(conn, instruction, comment, reason, board, allowance_only):
    """The existing renewal writer, with live custody rather than ambient subprocess identity."""
    from hermes_cli import kanban_scope_renewal as renewal, kanban_scope_renewal_cli as cli
    from hermes_cli import kanban_db as kb, kanban_db_sync as sync
    p = instruction.proof
    q = instruction.checked(conn, p["task"], p["episode"], p["runs"])
    actor = renewal.Actor("agent", q["session"], "chat", gateway=q["gateway"], profile=q["profile"])
    payload = renewal.prepare(conn, p["task"], episode=p["episode"], comment_id=comment,
                              reason=reason, actor=actor, allowance_only=allowance_only, owner_message=p)
    mode = sync.board_mode(conn)
    if mode == "off" and not sync.sync_state(conn):
        with kb.write_txn(conn):
            instruction.checked(conn, p["task"], p["episode"], p["runs"])
            kb._append_event(conn, p["task"], renewal.EVENT, payload)
        return payload
    if mode == "off":
        raise renewal.RenewalRefused("board_unavailable", "synced board is offline; nothing renewed")
    return cli._canonical(conn, board or sync.sync_state(conn)["board_id"], p["task"], payload, mode)


def _release_offer(conn, task, stored):
    """The stored ask is this home's own Release offer for the card's current stop, so a typed release answers
    exactly that ask. Any other ask (credentials, a physical step, an agent-written request) stays held."""
    from hermes_cli import kanban_release as legacy
    try:
        ask = json.loads(stored) if isinstance(stored, str) else stored
    except ValueError:
        return False
    return legacy.offered(conn, task, ask) == task


def ordinary(conn, task, episode):
    """Classify actual stop, annotation and receipt formats; unknowns stay held."""
    from hermes_cli import kanban_release as legacy, kanban_scope_renewal as renewal
    row = conn.execute("SELECT human_request, block_kind FROM tasks WHERE id=?", (task,)).fetchone()
    # needs_input is the kind the offer's own filing sets (kanban_release_offer._file, the sweep's _escalate/_refile),
    # so it holds the card only when the stored ask is not this home's Release offer; capability always holds.
    if row[1] == "capability" or ((row[0] or row[1] == "needs_input") and not _release_offer(conn, task, row[0])):
        raise ValueError("human_action_required: release does not answer a human ask or supply credentials/physical action")
    # scope_evidence deliberately excludes capability/decision/unknown causes.
    # An empty scope set is therefore NOT evidence of an ordinary budget stop.
    stop = legacy._newest_stop(conn, task)
    payload = legacy._payload(stop["payload"]) if stop else {}
    cause = payload.get("cause")
    if cause != "scope_stopped" and not (
            cause is None and isinstance(payload.get("reason"), str)
            and payload["reason"].startswith("Spend budget: ")):
        raise ValueError(f"nonadministrative_stop: stop cause {cause!r} is not an ordinary budget or scope stop; "
                         "credentials, physical action and unclassified decisions stay held")
    # Retaining an existing budget episode need not append another stop or
    # restriction row. Its terminal disposition still binds this exact episode.
    for event in conn.execute("SELECT payload FROM task_events WHERE task_id=? AND kind='decision_retained'", (task,)):
        retained = legacy._payload(event[0])
        if retained.get("episode_uid") == episode and retained.get("disposition", {}).get("reason") != "scope_stopped":
            raise ValueError("nonadministrative_stop: retained capability, decision or unclassified disposition stays held")
    covered = renewal.covered(conn, task)
    for event in renewal.scope_evidence(conn, task, episode):
        if renewal.key(event) in covered:
            continue
        payload = legacy._payload(event["payload"])
        if event["kind"] == "decision_retained":
            text = payload.get("disposition", {}).get("summary", "")
        else:
            text = payload.get("reason", "") if payload.get("cause") == "scope_stopped" else ""
            if not text and event.get("run_id") is not None:
                # Annotation on an existing budget stop: its own terminal receipt carries stop_on.
                receipts = conn.execute("SELECT payload FROM task_events WHERE task_id=? AND run_id=? "
                                        "AND kind='decision_retained'", (task, event["run_id"])).fetchall()
                data = [legacy._payload(r[0]) for r in receipts]
                summaries = [p.get("disposition", {}).get("summary", "") for p in data
                             if p.get("episode_uid") == episode and p.get("disposition", {}).get("reason") == "scope_stopped"]
                text = summaries[0] if len(summaries) == 1 else ""
        if not isinstance(text, str) or not any(
                text.startswith("[stop_on=" + kind + "]") for kind in ("run_budget", "owner_instruction", "same_error_three_times")):
            raise ValueError("nonadministrative_stop: safety, physical action and unclassified scope restrictions stay held")


def release(conn, task, *, runs=None, board=None, seen=None, gate=None, force: bool = False):
    """Shared tool/CLI entry. No caller-supplied writer or authorization payload unless force=True."""
    from hermes_cli import kanban_release as legacy, kanban_scope_renewal as renewal
    if force or legacy.release_open():
        return legacy.release(conn, task, runs=runs, board=board, seen=seen, force=bool(force))
    legacy._eligible(conn, task)  # safety and containment keep their precise reasons
    stop = legacy._newest_stop(conn, task)
    if stop is None:
        raise ValueError("not_held: no ordinary stop episode")
    instruction = capture(conn, task, renewal.key(stop), runs)
    amount = instruction.proof["runs"]

    def fence(c):
        try:
            instruction.checked(c, task, renewal.key(stop), amount)
        except ValueError as exc:
            return str(exc)
        return None

    # Parent-only admission precedes every possible write. A failure after this
    # point is unknown, never evidence that the deciding transaction rolled back.
    intent_uid = None
    if gate is not None:
        from hermes_cli.kanban_db_sync import uuid7
        intent_uid = uuid7()
        gate.admit(task, intent_uid=intent_uid)
    out = legacy.release(conn, task, runs=amount, board=board, seen=seen, instruction=instruction, precondition=fence)
    if out.get("ok"):
        receipt = legacy._release_event(conn, task)
        out["release_receipt"] = receipt
        out["execution_started"] = False
        if gate is not None:
            out.update(intent_uid=intent_uid, release_stage="applied")
    return out
