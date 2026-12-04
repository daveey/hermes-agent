"""Idempotent ``prompt.submit`` admission for the standalone sidecar (``hermes serve``).

The canonical gateway admits a Desktop prompt once per ``submission_id`` (its ledger's
``request_id``) and lists its pending admissions as ``pending_submissions``. The sidecar used to
refuse that key (``4000``), so Desktop resent every prompt identityless, which no retry can ever
deduplicate. This module gives the sidecar the same identity contract:

- a ``submission_id`` is reserved before admission and released on any refusal, so a refused send
  stays retryable under its identity;
- an admitted one is journaled durably (a ``session_events`` row deduplicated on
  ``(conversation root, EVENT_KIND, submission_id)``) before the receipt leaves, so a replay after a
  lost ACK, a recovery resume or a sidecar restart answers the original admission instead of
  running it twice;
- receipts carry the canonical admission statuses (``started`` / ``queued`` / ``terminal``), and
  ``session.info`` frames list the session's pending ones as ``pending_submissions`` (unfenced: the
  sidecar has no replay epoch, so Desktop applies its absence rule).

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
_ADMISSION_STATUS = {"streaming": "started", "steered": "started", "redirected": "started", "queued": "queued"}

_RESERVE_LOCK = threading.Lock()


def _submission_id_param(params: dict) -> str | None:
    value = params.get("submission_id")
    return value if isinstance(value, str) and value else None


def _submission_ledger(session: dict) -> dict:
    """``submission_id`` -> ``"admitting"`` | ``"admitted"``, oldest first (dicts keep insertion order)."""
    ledger = session.get("_submission_ledger")
    if not isinstance(ledger, dict):
        ledger = session["_submission_ledger"] = {}
    return ledger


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


def _submission_journal(session: dict, submission_id: str) -> bool | None:
    """Journal an admitted identity durably. ``True``: recorded now; ``False``: an earlier admission
    already holds it; ``None``: no store (nothing durable to dedupe against)."""
    key = str(session.get("session_key") or "")
    if not key:
        return None
    nonce = uuid.uuid4().hex
    try:
        with _session_db(session) as db, _persistence_for(db) as persistence:
            if persistence is None:
                return None
            root = persistence.lineage.conversation_root(key) or key
            event_id = persistence.messages.append_session_event(
                root, EVENT_KIND, "", {"nonce": nonce}, dedupe_key=submission_id)
            # The store answers an existing ``(session, kind, dedupe_key)`` with that row's id: only our
            # own nonce proves this append created it.
            held = persistence.messages.session_events(
                root, event_kind=EVENT_KIND, after_id=max(0, int(event_id) - 1), limit=1, include_lineage=False)
            return not held or (held[0].metadata or {}).get("nonce") == nonce
    except Exception:
        logger.warning("prompt submission journal unavailable for %s", key, exc_info=True)
        return None


def _submission_journaled(session: dict, submission_id: str) -> bool:
    """Whether the durable journal already holds this identity (a sidecar restart lost the memory)."""
    key = str(session.get("session_key") or "")
    if not key:
        return False
    try:
        with _session_db(session) as db, _persistence_for(db) as persistence:
            if persistence is None:
                return False
            root = persistence.lineage.conversation_root(key) or key
            after = 0
            while True:
                rows = persistence.messages.session_events(
                    root, event_kind=EVENT_KIND, after_id=after, limit=1000, include_lineage=True)
                if any(row.dedupe_key == submission_id for row in rows):
                    return True
                if len(rows) < 1000:
                    return False
                after = rows[-1].id
    except Exception:
        logger.warning("prompt submission journal read failed for %s", key, exc_info=True)
        return False


def _submission_replay(rid, sid: str, session: dict, submission_id: str) -> dict | None:
    """Reserve ``submission_id`` for this admission, or answer the admission that already holds it.

    ``None``: reserved, admit it (and settle with ``_submission_admitted`` / ``_submission_release``).
    A receipt: an earlier admission holds the identity, nothing new is admitted.
    ``4009``: another request is admitting it right now (busy; the client retries)."""
    ledger = _submission_ledger(session)
    with _RESERVE_LOCK:
        state = ledger.get(submission_id)
        if state == "admitting":
            return _err(rid, 4009, "session busy: this submission is being admitted")
        if state is None:
            ledger[submission_id] = "admitting"
    if state is None:
        if not _submission_journaled(session, submission_id):
            return None
        with _RESERVE_LOCK:
            ledger[submission_id] = "admitted"
    logger.info("prompt.submit replay of admitted submission %s on %s", submission_id, sid)
    return _ok(rid, {"status": _submission_status(session, submission_id), "submission_id": submission_id,
                     "session_id": sid})


def _submission_release(session: dict, submission_id: str) -> None:
    """The admission was refused: nothing holds the identity, a retry may admit it."""
    with _RESERVE_LOCK:
        ledger = _submission_ledger(session)
        if ledger.get(submission_id) == "admitting":
            del ledger[submission_id]


def _submission_admitted(sid: str, session: dict, submission_id: str, response: dict) -> dict:
    """Settle an admission: journal it, stamp the canonical receipt, publish the pending list."""
    result = response.get("result") if isinstance(response, dict) else None
    if not isinstance(result, dict):
        _submission_release(session, submission_id)
        return response
    if result.get("voice_stopped") is True:
        _submission_release(session, submission_id)  # nothing admitted: the stop phrase ended voice chat
        return response
    legacy = result.get("status")
    status = _ADMISSION_STATUS.get(legacy, "started") if isinstance(legacy, str) else "started"
    if status == "started" and result.get("forwarded") is not True:
        with session["history_lock"]:
            ids = session.setdefault("_turn_submission_ids", [])
            if legacy == "streaming":
                ids[:] = []  # a fresh turn: whatever the last one carried has settled
            if submission_id not in ids:
                ids.append(submission_id)
    if result.get("forwarded") is not True:
        # A forwarded prompt is journaled by the owner's ledger under this same identity.
        if _submission_journal(session, submission_id) is False:
            logger.warning("prompt.submit %s was journaled by an earlier admission", submission_id)
    with _RESERVE_LOCK:
        ledger = _submission_ledger(session)
        ledger.pop(submission_id, None)
        ledger[submission_id] = "admitted"
        for stale in [i for i, state in ledger.items() if state == "admitted"][:-_MEMORY]:
            del ledger[stale]
    result.update(status=status, submission_id=submission_id)
    _submission_publish(sid, session)
    return response


def _submission_pending(session: dict) -> list[dict]:
    rows = []
    texts = {}
    for envelope in ([session.get("queued_prompt")] + list(session.get("queued_prompts") or [])):
        if isinstance(envelope, dict):
            for i in envelope.get("submission_ids") or ():
                texts[i] = envelope.get("text") if isinstance(envelope.get("text"), str) else ""
    if session.get("running"):
        for i in session.get("_turn_submission_ids") or ():
            rows.append({"admission_id": i, "input_id": i, "status": "started", "user": ""})
    for i in _submission_queued_ids(session):
        rows.append({"admission_id": i, "input_id": i, "status": "queued", "user": texts.get(i, "")})
    return rows


def _submission_publish(sid: str, session: dict) -> None:
    """Emit ``pending_submissions`` when it changed; sessions that never saw an identity stay quiet."""
    if "_submission_ledger" not in session:
        return
    with session["history_lock"]:
        if not session.get("running"):
            session.pop("_turn_submission_ids", None)
        listed = _submission_pending(session)
        if listed == session.get("_submission_listed"):
            return
        session["_submission_listed"] = listed
    with contextlib.suppress(Exception):
        _emit("session.info", sid, {"stored_session_id": str(session.get("session_key") or ""),
                                    "pending_submissions": listed})


def register(server) -> None:
    """Publish this module's helpers onto ``server``, rebound to its globals."""
    bind_module(globals(), server, skip=("_",))
