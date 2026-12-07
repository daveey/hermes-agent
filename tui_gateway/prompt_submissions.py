"""Idempotent ``prompt.submit`` admission for the standalone sidecar (``hermes serve``).

The canonical gateway admits a Desktop prompt once per ``submission_id`` (its ledger's
``request_id``) and lists its pending admissions as ``pending_submissions``. The sidecar used to
refuse that key (``4000``), so Desktop resent every prompt identityless, which no retry can ever
deduplicate. This module gives the sidecar the same identity contract:

- a durable ``submission_id`` reservation precedes transcript/queue/worker side effects; definite
  refusals append a release so a refused send stays retryable under its identity;
- append-only reserved/admitted/refused transitions deduplicate on conversation root and the previous
  transition. Unavailable storage refuses BEFORE dispatch; an unresolved crash reservation refuses
  duplicate execution rather than guessing whether work ran. The reservation retains text/queue intent;
- forwarding durably selects the owner before handoff, so replays (including after restart) consult
  its ledger with the same identity, never dispatch locally or infer terminal from local absence;
- receipts carry the canonical admission statuses (``started`` / ``queued`` / ``terminal``); terminal
  is inferred only for admissions retained by this live context. A cold durable admission proves
  acceptance, not completion, so it refuses replay as unresolved instead of claiming terminal;
- ``session.info`` frames list pending admissions as ``pending_submissions`` only when every retained
  identity can be reconciled (unfenced: Desktop treats absence as authoritative). Crash reservations
  and foreign-context admissions with no local live binding withhold that field.

Clients that send no ``submission_id`` (Ink TUI, relays, hosted rooms) are untouched.
"""

from __future__ import annotations

import contextlib
import threading
import uuid

from .method_ctx import bind_module

# Bodies run against ``tui_gateway.server``'s globals (``bind_module``): they use its ``logger``,
# ``_ok``/``_err``/``_emit`` and store helpers, and only stdlib modules it imports itself.

EVENT_KIND = "prompt.submission"
# Admitted identities remembered per live session; older ones still answer from the durable journal.
_MEMORY = 512
# The legacy busy-path statuses as the canonical admission state they leave the prompt in.
_ADMISSION_STATUS = {"streaming": "started", "steered": "started", "redirected": "started",
                     "queued": "queued", "started": "started", "terminal": "terminal"}

_RESERVE_LOCK = threading.Lock()


def _submission_id_param(params: dict) -> str | None:
    value = params.get("submission_id")
    return value if isinstance(value, str) and value else None


def _submission_ledger(session: dict) -> dict:
    """``submission_id`` -> ``"admitting"`` | ``"admitted"``, oldest first (dicts keep insertion order)."""
    ledger = session.get("_submission_ledger")
    if not isinstance(ledger, dict):
        ledger = session["_submission_ledger"] = {}
        # One bounded context token survives entry eviction, but never ledger loss/restart.
        session["_submission_context"] = uuid.uuid4().hex
    return ledger


def _submission_local_record(session: dict, record: dict) -> bool:
    context = session.get("_submission_context")
    nonce = record.get("nonce")
    return bool(context and isinstance(nonce, str) and nonce.startswith(context + ":"))


def _submission_queued_ids(session: dict) -> list[str]:
    envelopes = ([session["queued_prompt"]] if isinstance(session.get("queued_prompt"), dict) else []) + [
        e for e in (session.get("queued_prompts") or []) if isinstance(e, dict)]
    return [i for envelope in envelopes for i in (envelope.get("submission_ids") or ())]


def _submission_status(session: dict, submission_id: str) -> str:
    """The admission state of an identity this session already admitted."""
    if submission_id in _submission_queued_ids(session):
        return "queued"
    if session.get("running") and submission_id in (session.get("_turn_submission_ids") or ()):
        return "started"
    return "terminal"


def _submission_record(session: dict, submission_id: str) -> dict | None:
    """Latest durable transition, or None on unavailable storage (never proof of absence)."""
    key = str(session.get("session_key") or "")
    session["_submission_reconciliation_unknown"] = True
    if not key:
        return None
    try:
        with _session_db(session) as db, _persistence_for(db) as persistence:
            if persistence is None:
                return None
            root = persistence.lineage.conversation_root(key) or key
            after, records = 0, {}
            while True:
                rows = persistence.messages.session_events(
                    root, event_kind=EVENT_KIND, after_id=after, limit=1000, include_lineage=True)
                for row in rows:
                    metadata = dict(row.metadata or {})
                    # CP's deployed append contract has no consumed state. A completed
                    # stop is an admitted non-turn operation with its exact replay result.
                    if metadata.get("state") == "admitted" and metadata.get("work") == {"voice_stopped": True}:
                        metadata["state"] = "consumed"
                    identity = metadata.get("submission_id", row.dedupe_key)
                    if isinstance(identity, str):
                        records[identity] = {"state": "admitted", **metadata}
                if len(rows) < 1000:
                    with session["history_lock"]:
                        forwarded = {i: r.get("nonce", "") for i, r in records.items() if r["state"] == "forwarded"}
                        session["_submission_forward_tokens"] = forwarded
                        session["_submission_owner_unresolved"] = set(forwarded) - session.get("_submission_owner_states", {}).keys()
                        # A retained crash reservation is not proof that work was absent.
                        # Only this context's live reservation can be reconciled locally.
                        local = session.get("_submission_reservations", {})
                        session["_submission_reconciliation_unknown"] = any(
                            (r["state"] == "reserved" and local.get(i) != r.get("nonce"))
                            or (r["state"] == "admitted" and _submission_ledger(session).get(i) != "admitted"
                                and not _submission_local_record(session, r)
                                and _submission_status(session, i) == "terminal")
                            for i, r in records.items())
                    return records.get(submission_id, {})
                after = rows[-1].id
    except Exception:
        logger.warning("prompt submission journal read failed for %s", key, exc_info=True)
        return None


def _submission_transition(session: dict, submission_id: str, state: str,
                           predecessor: str = "", work: dict | None = None) -> dict | None:
    """Append and read back a fenced transition. Competing reservations share a dedupe key.

    A crash leaves a reserved identity unresolved, never eligible to execute again. The reservation
    retains its text and queue intent for recovery; only a definite pre-dispatch refusal releases it.
    """
    key = str(session.get("session_key") or "")
    _submission_ledger(session)
    nonce = session["_submission_context"] + ":" + uuid.uuid4().hex
    wire_state = "admitted" if state == "consumed" else state
    metadata = {"submission_id": submission_id, "state": wire_state, "nonce": nonce}
    if work is not None:
        metadata["work"] = work
    # Replay and refusal compete for ONE successor of a handoff token. A stale read in
    # another process must not append a release after that token already granted a replay.
    edge = "handoff" if state in {"forwarded", "refused", "consumed"} else state
    # Client ids are arbitrary strings, never event keys. Encode every edge (including
    # the initial reservation) in one injective namespace. Metadata remains the lookup
    # authority, so already-written raw/concatenated keys continue to replay unchanged.
    import json
    dedupe = json.dumps(["prompt.submission.v1", submission_id, edge, predecessor], separators=(",", ":"))
    try:
        with _session_db(session) as db, _persistence_for(db) as persistence:
            if persistence is None or not key:
                return None
            root = persistence.lineage.conversation_root(key) or key
            event_id = persistence.messages.append_session_event(
                root, EVENT_KIND, "", metadata, dedupe_key=dedupe)
            rows = persistence.messages.session_events(
                root, event_kind=EVENT_KIND, after_id=max(0, int(event_id) - 1), limit=1, include_lineage=False)
            if not rows or rows[0].id != event_id:
                return None
            held = dict(rows[0].metadata or {})
            return held if held.get("nonce") == nonce else None
    except Exception:
        logger.warning("prompt submission journal unavailable for %s", key, exc_info=True)
        return None


def _submission_journaled(session: dict, submission_id: str) -> bool | None:
    record = _submission_record(session, submission_id)
    return None if record is None else record.get("state") in {"reserved", "admitted"}


def _submission_replay(rid, sid: str, session: dict, submission_id: str, params: dict | None = None) -> dict | None:
    """Fence a new admission durably BEFORE any transcript, queue or worker side effect."""
    ledger = _submission_ledger(session)
    owner_replay = False
    forward_token = None
    with _RESERVE_LOCK:
        state = ledger.get(submission_id)
        if state == "admitting":
            return _err(rid, 4009, "session busy: this submission is being admitted")
        if state != "admitted":
            # Persist a brand-new draft session row before reading its submission journal:
            # Aurora's GET /v1/sessions/{id}/events returns 404 (not empty) until the row exists,
            # which fail-closed page validation must reject as unavailable storage.
            try:
                row_ok = _ensure_session_db_row(session) is not False
            except Exception:
                logger.warning("prompt submission row persist failed for %s", session.get("session_key"), exc_info=True)
                row_ok = False
            if not row_ok:
                return _err(rid, 4009, "submission identity store unavailable; nothing dispatched")
            record = _submission_record(session, submission_id)
            if record is None:
                return _err(rid, 4009, "submission identity store unavailable; nothing dispatched")
            if record.get("state") == "consumed":
                return _ok(rid, dict(record["work"]))
            if record.get("state") == "reserved":
                return _err(rid, 4009, "submission admission unresolved; refusing duplicate dispatch")
            if record.get("state") in {"forwarded", "owner_terminal"}:
                if record["state"] == "forwarded":
                    # A second handoff revokes the first invocation's release authority BEFORE
                    # dialing. Its owner ACK may arrive after that first invocation refuses.
                    replay = _submission_transition(session, submission_id, "forwarded", record.get("nonce", ""))
                    if replay is None:
                        return _err(rid, 4009, "submission owner replay fence unavailable; nothing forwarded")
                    session.setdefault("_submission_forward_tokens", {})[submission_id] = replay["nonce"]
                    forward_token = replay["nonce"]
                ledger[submission_id] = "forwarded"
                owner_replay = True
            elif record.get("state") != "admitted":
                work = {"text": (params or {}).get("text", ""), "queued": bool((params or {}).get("queued"))}
                reserved = _submission_transition(session, submission_id, "reserved", record.get("nonce", ""), work)
                if reserved is None:
                    return _err(rid, 4009, "submission identity reservation unavailable; nothing dispatched")
                session.setdefault("_submission_reservations", {})[submission_id] = reserved["nonce"]
                ledger[submission_id] = "admitting"
                return None
            else:
                # Durable acceptance is not completion evidence. A different serving
                # process cannot observe this turn through its own empty local state.
                if (_submission_status(session, submission_id) == "terminal"
                        and not _submission_local_record(session, record)):
                    return _err(rid, 4009, "submission accepted by another context; completion unconfirmed")
                # A durable replay does not reinsert an evicted cache entry.
    if owner_replay:
        return _submission_owner_replay(rid, sid, session, submission_id, params or {}, forward_token)
    with session["history_lock"]:
        status = _submission_status(session, submission_id)
    return _ok(rid, {"status": status, "submission_id": submission_id, "session_id": sid})


def _submission_release(session: dict, submission_id: str, *, refused_forward: bool = False,
                        forward_token: str | None = None, reservation_token: str | None = None) -> None:
    """Release proven refusals only; forwarding requires explicit evidence of no handoff/commit."""
    with _RESERVE_LOCK:
        if refused_forward:
            record = _submission_record(session, submission_id)
            if (not forward_token or record is None or record.get("state") != "forwarded"
                    or record.get("nonce") != forward_token):
                return  # another handoff (even without its ACK) or unreadable custody forbids release
        tokens = session.get("_submission_forward_tokens" if refused_forward else "_submission_reservations", {})
        nonce = tokens.get(submission_id)
        if not refused_forward and (not reservation_token or nonce != reservation_token):
            return  # cleanup cannot touch a successor reservation or owner handoff
        if nonce:
            if _submission_transition(session, submission_id, "refused", nonce) is None:
                return  # failed release retains durable custody and reconciliation uncertainty
            tokens.pop(submission_id, None)
            if refused_forward:
                with session["history_lock"]:
                    session.get("_submission_owner_unresolved", set()).discard(submission_id)
                    session.get("_submission_owner_pending", {}).pop(submission_id, None)
                    session.get("_submission_owner_states", {}).pop(submission_id, None)
                    session.get("_submission_owner_observed", set()).discard(submission_id)
        _submission_ledger(session).pop(submission_id, None)


def _submission_forward(session: dict, submission_id: str | None) -> str | bool:
    """Durably select the owner BEFORE the network handoff. Never fall back to local execution."""
    if submission_id is None:
        return True
    with _RESERVE_LOCK:
        nonce = session.get("_submission_reservations", {}).get(submission_id)
        forwarded = _submission_transition(session, submission_id, "forwarded", nonce) if nonce else None
        if forwarded is None:
            return False
        session["_submission_reservations"].pop(submission_id, None)
        _submission_ledger(session)[submission_id] = "forwarded"
        with session["history_lock"]:
            session.setdefault("_submission_forward_tokens", {})[submission_id] = forwarded["nonce"]
            session.setdefault("_submission_owner_unresolved", set()).add(submission_id)
    return forwarded["nonce"]


def _submission_owner_replay(rid, sid: str, session: dict, submission_id: str, params: dict,
                             token: str | None) -> dict:
    from tui_gateway import owner_forward
    from hermes_cli.input_sanitize import sanitize_user_prompt_text
    raw_text = params.get("text", "")
    text = sanitize_user_prompt_text(raw_text) if isinstance(raw_text, str) else raw_text
    try:
        receipt = owner_forward.forward_prompt(sid, session, text, submission_id=submission_id)
    except Exception:
        logger.warning("owner submission replay unavailable for %s", submission_id, exc_info=True)
        return _err(rid, 4009, "owner admission unconfirmed; retry this same submission identity")
    response = _ok(rid, {**receipt, "forwarded": True})
    return _submission_admitted(sid, session, submission_id, response, forward_token=token)


def _submission_owner_pending(sid: str, session: dict, submission_id: str, admission_id: str, status: str,
                              text: str | None = None) -> None:
    """Retain owner-held work independently of local running/queue absence."""
    with session["history_lock"]:
        states = session.setdefault("_submission_owner_states", {})
        rank = {"queued": 0, "started": 1, "terminal": 2}
        if status not in rank or rank.get(states.get(submission_id), -1) > rank[status]:
            return
        states[submission_id] = status
        session.setdefault("_submission_owner_unresolved", set()).discard(submission_id)
        pending = session.setdefault("_submission_owner_pending", {})
        if status == "terminal":
            pending.pop(submission_id, None)
        elif status in {"queued", "started"}:
            user = text if isinstance(text, str) else pending.get(submission_id, {}).get("user", "")
            pending[submission_id] = {"admission_id": admission_id, "input_id": submission_id,
                                      "status": status, "user": user}
        token = session.get("_submission_forward_tokens", {}).get(submission_id)
    if status == "terminal" and token:
        _submission_transition(session, submission_id, "owner_terminal", token)
    _submission_publish(sid, session)


def _submission_admitted(sid: str, session: dict, submission_id: str, response: dict, *,
                         reservation_token: str | None = None, forward_token: str | None = None) -> dict:
    """Settle an admission: journal it, stamp the canonical receipt, publish the pending list."""
    result = response.get("result") if isinstance(response, dict) else None
    if not isinstance(result, dict):
        _submission_release(session, submission_id, reservation_token=reservation_token)
        return response
    if result.get("voice_stopped") is True:
        # The initial owner handoff carries invocation-local custody in the internal
        # response envelope; strip it before the RPC receipt can leave this wrapper.
        forward_token = response.pop("_submission_forward_token", forward_token)
        forwarded = result.get("forwarded") is True
        token = forward_token if forwarded else reservation_token
        with _RESERVE_LOCK:
            record = _submission_record(session, submission_id)
            tokens = session.get("_submission_forward_tokens" if forwarded else "_submission_reservations", {})
            if (not token or tokens.get(submission_id) != token or record is None
                    or record.get("nonce") != token
                    or _submission_transition(session, submission_id, "consumed", token,
                                              {"voice_stopped": True}) is None):
                return _err(response.get("id"), 4009, "voice stop outcome unconfirmed; retry this same submission identity")
            tokens.pop(submission_id, None)
            _submission_ledger(session).pop(submission_id, None)
            if forwarded:
                with session["history_lock"]:
                    session.get("_submission_owner_unresolved", set()).discard(submission_id)
                    session.get("_submission_owner_pending", {}).pop(submission_id, None)
                    session.get("_submission_owner_states", {}).pop(submission_id, None)
                    session.get("_submission_owner_observed", set()).discard(submission_id)
        result.pop("forwarded", None)
        _submission_publish(sid, session)
        return response
    legacy = result.get("status")
    status = _ADMISSION_STATUS.get(legacy, "started") if isinstance(legacy, str) else "started"
    if result.get("forwarded") is True:
        # No local admitted/terminal cache: every replay asks the owner with the same request_id.
        if submission_id not in session.get("_submission_owner_observed", ()):
            _submission_owner_pending(sid, session, submission_id, result.get("admission_id") or submission_id, status)
        result.update(status=status, submission_id=submission_id)
        return response
    # Keep the live token visible while appending: a concurrent journal reader may
    # still see reserved. Retire it only with the admitted cache under the reader's
    # custody lock; a failed append retains the durable reservation's live binding.
    nonce = session.get("_submission_reservations", {}).get(submission_id, "")
    admitted = _submission_transition(session, submission_id, "admitted", nonce) if nonce else None
    with _RESERVE_LOCK:
        ledger = _submission_ledger(session)
        ledger.pop(submission_id, None)
        ledger[submission_id] = "admitted"
        if admitted is not None:
            session.get("_submission_reservations", {}).pop(submission_id, None)
        for stale in [i for i, state in ledger.items() if state == "admitted"][:-_MEMORY]:
            del ledger[stale]
    result.update(status=status, submission_id=submission_id)
    _submission_publish(sid, session)
    return response


def _submission_pending(session: dict) -> list[dict]:
    rows = list(session.get("_submission_owner_pending", {}).values())
    texts = {}
    for envelope in ([session.get("queued_prompt")] + list(session.get("queued_prompts") or [])):
        if isinstance(envelope, dict):
            for i in envelope.get("submission_ids") or ():
                texts[i] = envelope.get("text") if isinstance(envelope.get("text"), str) else ""
    if session.get("running"):
        steers = {identity: text for _, _, text, identity in session.get("_submission_steers", ())}
        for i in session.get("_turn_submission_ids") or ():
            rows.append({"admission_id": i, "input_id": i, "status": "started", "user": steers.get(i, ""),
                         **({"steering": True} if i in steers else {})})
    for i in _submission_queued_ids(session):
        rows.append({"admission_id": i, "input_id": i, "status": "queued", "user": texts.get(i, "")})
    return rows


def _submission_snapshot(session: dict, *, locked: bool = False) -> dict:
    """Unfenced pending projection, or no field when absence cannot be authoritative."""
    if "_submission_ledger" not in session:
        return {}
    if not locked:
        # Info also runs inside callers' non-reentrant history lock. Omission is safer
        # than either deadlocking there or publishing another writer's partial absence.
        lock = session["history_lock"]
        if not lock.acquire(blocking=False):
            return {}
        try:
            return _submission_snapshot(session, locked=True)
        finally:
            lock.release()
    if (session.get("_submission_reconciliation_unknown") or session.get("_submission_owner_unresolved")
            or "admitting" in session["_submission_ledger"].values()):
        return {}
    return {"pending_submissions": _submission_pending(session)}


def _submission_correction_lock(session: dict):
    """Serialize correction acceptance with turn settlement, never under history_lock."""
    return session.setdefault("_submission_correction_lock", threading.RLock())


def _submission_try_steer(session: dict, agent, text: str, identity: str, method: str = "steer") -> bool:
    """Ticket canonical corrections; older agents without exact settlement queue instead."""
    if not callable(getattr(agent, "withdraw_steer", None)):
        return False
    ticket = object()
    if not getattr(agent, method)(text, ticket=ticket):
        return False
    session.setdefault("_submission_steers", []).append((agent, ticket, text, identity))
    return True


def _submission_requeue_steers(session: dict) -> None:
    """Return only unread ticketed corrections to their own successor envelope."""
    for agent, ticket, text, identity in session.pop("_submission_steers", []):
        if agent.withdraw_steer(ticket):
            with session["history_lock"]:
                envelope = _enqueue_prompt(session, text, session.get("transport"), submission_id=identity)
                if envelope is not None:
                    _persist_queued_user_row(session, envelope, None)


def _submission_publish(sid: str, session: dict) -> None:
    """Push changed snapshots; resume also reads them independently of this global push cache."""
    if "_submission_ledger" not in session:
        return
    # A later capture must not overtake an earlier delivery: clients treat absence
    # as retirement. Do not hold history_lock while emitting to external listeners.
    with session.setdefault("_submission_publish_lock", threading.RLock()):
        with session["history_lock"]:
            if not session.get("running"):
                session.pop("_turn_submission_ids", None)
            snapshot = _submission_snapshot(session, locked=True)
            if not snapshot:
                return
            listed = snapshot["pending_submissions"]
            if listed == session.get("_submission_listed"):
                return
            session["_submission_listed"] = listed
        with contextlib.suppress(Exception):
            _emit("session.info", sid, {"stored_session_id": str(session.get("session_key") or ""),
                                        "pending_submissions": listed})


def register(server) -> None:
    """Publish this module's helpers onto ``server``, rebound to its globals."""
    bind_module(globals(), server, skip=("_",))
