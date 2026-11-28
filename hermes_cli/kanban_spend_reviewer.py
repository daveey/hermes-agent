"""Immediate ordinary-stop review and delayed canonical caused-stop review. [daveey]

Scope/capability stops use ``kanban_spend_caused_review`` after the configured
notice delay. Safety stops are excluded. Caused verdicts never use local grant
or renewal: only the Board spend_review operation can settle them, with exact
authenticated receipt readback. Lifecycle projection remains normal sync's job.
The ordinary-stop behavior described below is unchanged.

Before this, a spend stop (``kanban_spend_budget.hold``) asked the creator chat to decide, or opened a
decision card when no chat was live. Over 2026-11-17..24 the hub saw 488 stops: chats took a median 3.8 min
but a 90th percentile of 4.3 h, decision cards (queued behind every other card) 12 min / 7.5 h, and 33 cards
sat for up to 40 h. The reviewer decides at once, outside the worker queue:

* **Queue.** When the home board routes a new ordinary stop (``kanban_spend_decision.ensure_producer``), an
  eligible card gets ``spend_review_queued`` instead of a chat notice or decision card. A stop already routed
  to a chat or decision card that has not been decided for ``BACKLOG_AFTER`` seconds is queued too. Each stop
  (episode) gets at most one review.
* **Run.** Every dispatcher tick (``start_due``, from the maintenance sweep, before the worker cap) starts due
  reviews in daemon threads, at most ``MAX_CONCURRENT`` per process, with a ``LEASE_SECONDS`` lease
  (``spend_review_started``); the judge call is bounded by ``TIMEOUT`` end to end, an expired lease is retried,
  and after ``MAX_ATTEMPTS`` the stop is escalated. A one-shot ``hermes kanban dispatch`` waits for the reviews
  it started (``wait_for_reviews``). Turning the reviewer off releases queued and running stops to the usual
  routing.
* **Judge.** One subscription-model call reads the card, its stop, the runs and comments of the stopped
  window, and answers ``grant`` (N runs) or ``escalate``.
* **Queue only** an eligible stop: the reviewer is on, the stop is ordinary (not scope or safety), the card is a
  home card and not itself a decision card, no closed decision card already disposed of the stop, and the card
  has had fewer than ``kanban.spend_review_max_grants`` (default 2) reviewer grants since the last decision
  someone else made. One review per stop, so these hold for the grant too.
* **Grant** only when code also checks: N is at most the allowance that just ran out (and
  ``kanban_spend_promote.MAX_RUNS``); the judge quoted at least ``QUOTE_MIN`` characters verbatim from that
  window's run summaries or non-system comments as progress; and, again under the write lock, the stop is still
  the card's current, ordinary, pending, undisposed stop, still in triage, with no human comment or budget
  decision since and no open parent. Any promotion (including a plain manual promotion without a budget
  grant) followed by triage with zero new runs requires the owner to reconcile it; the reviewer must not grant.
  The grant is the decision card's promotion (``kanban_spend_promote.apply``):
  status ready, a ``spend_budget_set`` of exactly N runs, a ``promoted_manual`` that opens a fresh window,
  and a comment. An open decision card for the same stop is archived as decided.
* **Escalate** otherwise (``spend_review_escalated`` plus a comment with the reason): the stop is routed the
  usual way, so the creator chat is woken or a decision card is opened.

``kanban.spend_review: false`` turns the reviewer off.
"""
from __future__ import annotations

import contextvars
import json
import logging
import re
import sqlite3
import threading
import time
from typing import Any, Optional

logger = logging.getLogger(__name__)

QUEUED = "spend_review_queued"
STARTED = "spend_review_started"
GRANTED = "spend_review_granted"
ESCALATED = "spend_review_escalated"
SETTLED = "spend_review_settled"
KINDS = (QUEUED, STARTED, GRANTED, ESCALATED, SETTLED)
AUTHOR = "kanban-spend-reviewer"
ROUTE_CLASS = "class:standard"  # model-neutral: the managed subscription registry picks the concrete route
TIMEOUT = 90
LEASE_SECONDS = 300
MAX_ATTEMPTS = 2
MAX_CONCURRENT = 3
BACKLOG_AFTER = 300
DEFAULT_MAX_GRANTS = 2
QUOTE_MIN = 30
_TEXT_MAX = 1500

_INFLIGHT: set[tuple[str, str]] = set()
_LOCK = threading.Lock()
_THREADS: list = []


def _config(cfg: Optional[dict]) -> dict:
    if cfg is None:
        try:
            from hermes_cli.config import load_config
            cfg = load_config()
        except Exception:  # health: allow BLE001 -- an unreadable config keeps the reviewer's defaults
            logger.warning("kanban: spend reviewer could not read config; using defaults", exc_info=True)
            cfg = {}
    section = (cfg or {}).get("kanban") or {}
    return section if isinstance(section, dict) else {}


def review_after_seconds(cfg: Optional[dict] = None) -> int:
    """Delay before reviewing an already-routed stop; invalid values use five minutes."""
    raw = _config(cfg).get("spend_review_after_seconds", BACKLOG_AFTER)
    return raw if isinstance(raw, int) and not isinstance(raw, bool) and raw >= 0 else BACKLOG_AFTER


def settings(cfg: Optional[dict] = None) -> tuple[bool, int]:
    """Reviewer enablement and consecutive-grant cap (keeps the existing caller contract)."""
    section = _config(cfg)
    enabled = section.get("spend_review", True) is not False
    raw = section.get("spend_review_max_grants", DEFAULT_MAX_GRANTS)
    grants = raw if isinstance(raw, int) and not isinstance(raw, bool) and raw >= 0 else DEFAULT_MAX_GRANTS
    return enabled, grants


def _payload(raw: Any) -> dict:
    try:
        data = json.loads(raw or "{}")
    except (TypeError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _review_events(conn: sqlite3.Connection, task_id: str, episode: str) -> list[dict]:
    rows = conn.execute(f"SELECT id, kind, payload, created_at FROM task_events WHERE task_id = ? AND kind IN "
                        f"({','.join('?' * len(KINDS))}) ORDER BY id", (task_id, *KINDS)).fetchall()
    return [{"id": r[0], "kind": r[1], "payload": _payload(r[2]), "created_at": r[3]} for r in rows
            if _payload(r[2]).get("episode") == episode]


def state(conn: sqlite3.Connection, task_id: str, episode: str) -> Optional[str]:
    """The newest review event kind for this stop, or None when it was never queued."""
    events = _review_events(conn, task_id, episode)
    return events[-1]["kind"] if events else None


def holds(conn: sqlite3.Connection, task_id: str, episode: str) -> bool:
    """While a review is queued or running the stop needs no other decision route. With the reviewer off, a
    queued or running review holds nothing: the stop routes as usual."""
    from hermes_cli.kanban_spend_caused_review import CAUSES, effective_cause
    from hermes_cli.kanban_spend_decision import MalformedStop, strict_episode
    try:
        stop = strict_episode(conn, task_id)
    except MalformedStop:
        return False  # an unreadable stop is never under review: it routes as usual
    cause = effective_cause(conn, task_id, stop) if stop else None
    if cause and cause not in CAUSES:
        return False
    return state(conn, task_id, episode) in (QUEUED, STARTED) and settings()[0]


def episode_of(stop: Optional[dict]) -> Optional[str]:
    return (stop.get("uid") or str(stop["id"])) if stop else None


def _by_reviewer(kind: str, payload: dict) -> bool:
    who = payload.get("by") if kind == "spend_budget_set" else payload.get("actor")
    return who == AUTHOR


def consecutive_grants(conn: sqlite3.Connection, task_id: str) -> int:
    """Reviewer grants since the last budget decision anyone else recorded."""
    count = 0
    for kind, raw in conn.execute(
            "SELECT kind, payload FROM task_events WHERE task_id = ? AND kind IN (?, 'spend_budget_set', "
            "'promoted_manual') ORDER BY id DESC", (task_id, GRANTED)).fetchall():
        payload = _payload(raw)
        if kind == GRANTED:
            count += 1
        elif not _by_reviewer(kind, payload):
            break
    return count


def eligible(conn: sqlite3.Connection, task_id: str, episode: str, cfg: Optional[tuple[bool, int]] = None,
             *, resolved_human: bool = False) -> bool:
    """An ordinary, undisposed stop on a home card that has not been reviewed and is under the grant cap."""
    from hermes_cli import kanban_spend_decision as decision
    from hermes_cli.kanban_refusal_receipt import restricted
    from hermes_cli.kanban_wake_check import foreign_copy
    from hermes_cli import kanban_spend_caused_review as caused
    from hermes_cli.kanban_home_transfer import frozen
    enabled, max_grants = cfg or settings()
    if not enabled or frozen(conn, task_id) or state(conn, task_id, episode) is not None or foreign_copy(conn, task_id):
        return False
    if restricted(conn, task_id) or _disposed(conn, task_id, episode):
        return False
    try:
        stop = decision.strict_episode(conn, task_id)
    except decision.MalformedStop:
        return False  # never queued or granted; the hold and its owner route are retained
    if stop is None or episode_of(stop) != episode or _human_after_stop(conn, task_id, stop):
        return False
    cause = caused.effective_cause(conn, task_id, stop)
    if cause in caused.CAUSES:
        if caused.fenced(conn, task_id, resolved_human=resolved_human) or caused.grant_count(conn, task_id) >= min(max_grants, 2):
            return False
    elif cause or decision.execution_restricted(conn, task_id):
        return False
    row = conn.execute("SELECT created_by FROM tasks WHERE id = ?", (task_id,)).fetchone()
    if row is None or row[0] == "kanban-spend-budget" or conn.execute(
            "SELECT 1 FROM task_events WHERE task_id = ? AND kind = 'administrative_decision'", (task_id,)).fetchone():
        return False  # a decision card that ran out decides nothing about itself
    return consecutive_grants(conn, task_id) < max_grants


def _disposed(conn: sqlite3.Connection, task_id: str, episode: str) -> bool:
    """A closed decision card for this stop is a disposition (``episode_route`` kind ``dismissed``), not release."""
    from hermes_cli.kanban_spend_decision import episode_route
    return (episode_route(conn, task_id, episode) or {}).get("kind") == "dismissed"


def queue(conn: sqlite3.Connection, task_id: str, episode: str, *, backlog: bool = False,
          cfg: Optional[tuple[bool, int]] = None, now: Optional[int] = None, resolved_human: bool = False) -> bool:
    """Inside the caller's write transaction: queue one review of ``episode`` when eligible."""
    from hermes_cli import kanban_db as kb
    if not eligible(conn, task_id, episode, cfg, resolved_human=resolved_human):
        return False
    from hermes_cli import kanban_spend_caused_review as caused
    from hermes_cli.kanban_spend_decision import strict_episode as pending_episode
    if caused.effective_cause(conn, task_id, pending_episode(conn, task_id)) in caused.CAUSES:
        noticed = _notice_at(conn, task_id, episode)
        clock = int(time.time()) if now is None else now
        if not backlog or noticed is None or noticed > clock - review_after_seconds():
            return False  # caused stops first receive the ordinary owner route and delay
    kb._append_event(conn, task_id, QUEUED, {"episode": episode, "backlog": backlog})
    return True


# --- dispatcher side ---------------------------------------------------------------------------------------------

def _db_path(conn: sqlite3.Connection) -> str:
    return next((row[2] for row in conn.execute("PRAGMA database_list") if row[1] == "main"), "")


def _current_episode(conn: sqlite3.Connection, task_id: str) -> Optional[str]:
    from hermes_cli import kanban_spend_decision as decision
    return episode_of(decision.pending_episode(conn, task_id))


def _notice_at(conn: sqlite3.Connection, task_id: str, episode: str) -> Optional[int]:
    from hermes_cli.kanban_spend_decision import NOTICE
    row = conn.execute("SELECT MIN(created_at) FROM task_events WHERE task_id = ? AND kind = ? AND json_valid(payload) "
                       "AND json_extract(payload, '$.episode') = ?", (task_id, NOTICE, episode)).fetchone()
    return row[0] if row else None


def queue_backlog(conn: sqlite3.Connection, *, now: int, cfg: tuple[bool, int],
                  skip: frozenset | set = frozenset(), reader=None) -> list[str]:
    """Stops routed to a chat or decision card that nobody decided within ``BACKLOG_AFTER`` seconds of that
    stop's own notice. Eligibility is read first, so an ineligible stop never takes the write lock.
    Canonical human-residue reads share one bounded Reader per pass (count, wall clock, first outage)."""
    from hermes_cli import kanban_db as kb
    from hermes_cli import kanban_spend_human_resolution as human
    from hermes_cli.kanban_spend_decision import NOTICE
    reader = reader if reader is not None else human.Reader()
    delay = review_after_seconds()
    rows = conn.execute("SELECT DISTINCT t.id FROM tasks t JOIN task_events e ON e.task_id = t.id "
                        "WHERE t.status = 'triage' AND e.kind = ? AND e.created_at <= ? ORDER BY t.id",
                        (NOTICE, now - delay)).fetchall()
    # Round-robin: a pass whose read budget ran out resumes after the last card it read,
    # so the same first cards never starve the rest of the backlog.
    after = _BACKLOG_CURSOR.get('after')
    if after is not None:
        rows = [r for r in rows if r[0] > after] + [r for r in rows if r[0] <= after]
    last_read, deferred = None, False
    queued = []
    for (task_id,) in rows:
        try:
            episode = None if task_id in skip else _current_episode(conn, task_id)
            noticed = _notice_at(conn, task_id, episode) if episode else None
            if episode is None or noticed is None or noticed > now - delay:
                continue
            from hermes_cli import kanban_spend_caused_review as caused
            from hermes_cli.kanban_spend_decision import strict_episode
            resolution = None
            if human.residue(conn, task_id) and caused.effective_cause(conn, task_id, strict_episode(conn, task_id)) in caused.CAUSES:
                # Optimistic residue exemption screens only the cheap independent
                # predicates. It never queues or grants without the private read.
                if not eligible(conn, task_id, episode, cfg, resolved_human=True):
                    continue
                resolution = reader.observe(conn, task_id)
                if resolution == 'deferred':
                    deferred = True
                else:
                    last_read = task_id
                if resolution != 'resolved':
                    # 'deferred' (pass budget spent) retries next pass without a diagnostic;
                    # an old Board ('unsupported') holds like an unavailable proof.
                    if resolution != 'deferred':
                        human.diagnose(conn, task_id, episode,
                                       'unavailable' if resolution == 'unsupported' else resolution)
                    continue
            if not eligible(conn, task_id, episode, cfg, resolved_human=resolution == 'resolved'):
                continue
            with kb.write_txn(conn):
                if _current_episode(conn, task_id) == episode and queue(conn, task_id, episode, backlog=True, cfg=cfg, now=now,
                                                                       resolved_human=resolution == 'resolved'):
                    queued.append(task_id)
        except Exception:  # health: allow BLE001 -- per-card boundary; rollback retains this hold, siblings proceed
            logger.exception("kanban: spend review backlog skipped %s; hold retained", task_id)
    # A pass latched by a Board-wide failure resumes after the card that tripped it,
    # so a card whose read keeps failing cannot hold the head of every later pass.
    _BACKLOG_CURSOR['after'] = (reader.tripped if reader.down else None) or (last_read if deferred else None)
    return queued


#: Process-local round-robin position for budgeted backlog reads (advisory ordering only).
_BACKLOG_CURSOR: dict = {}


def _episode_or_none(conn: sqlite3.Connection, task_id: str) -> Optional[str]:
    try:
        return _current_episode(conn, task_id)
    except Exception:  # health: allow BLE001 -- an unreadable stop is never started; its hold is retained
        logger.exception("kanban: spend review skipped %s; hold retained", task_id)
        return None


def _due(conn: sqlite3.Connection, now: int, skip) -> list[tuple[str, str, int]]:
    from hermes_cli import kanban_spend_review_request as journal
    from hermes_cli.kanban_home_transfer import frozen as home_frozen
    # Only requests whose review is not known to have ended: the journal keeps every request for good, so
    # reading all of it here would grow each dispatcher tick with history.
    frozen = set(journal.open_keys(conn))
    rows = conn.execute("SELECT DISTINCT e.task_id FROM task_events e JOIN tasks t ON t.id = e.task_id "
                        "WHERE e.kind = ? AND t.status = 'triage'", (QUEUED,)).fetchall()
    candidates = {(task_id, _episode_or_none(conn, task_id)) for (task_id,) in rows
                  if task_id not in skip and not home_frozen(conn, task_id)}
    candidates.update(frozen)
    due, ended = [], []
    for task_id, episode in sorted(candidates, key=str):
        if task_id in skip or home_frozen(conn, task_id) or episode is None:
            continue
        try:
            from hermes_cli import kanban_spend_caused_review as caused
            from hermes_cli.kanban_spend_decision import strict_episode as pending_episode
            stop = pending_episode(conn, task_id)
            cause = caused.effective_cause(conn, task_id, stop) if stop else None
            if cause in caused.CAUSES and not journal.get(conn, task_id, episode):
                noticed = _notice_at(conn, task_id, episode)
                if noticed is None or noticed > now - review_after_seconds():
                    continue  # an annotation cannot inherit an ordinary stop's immediate start
            events = _review_events(conn, task_id, episode)
        except Exception:  # health: allow BLE001 -- per-card boundary; this hold is retained, siblings proceed
            logger.exception("kanban: spend review skipped %s; hold retained", task_id)
            continue
        if not events or events[-1]["kind"] not in (QUEUED, STARTED):
            if events and (task_id, episode) in frozen:
                ended.append((task_id, episode))
            continue
        last = events[-1]
        if last["kind"] == STARTED and int(last["payload"].get("deadline") or 0) > now:
            continue
        due.append((task_id, episode, sum(1 for e in events if e["kind"] == STARTED)))
    if ended and not conn.in_transaction:
        try:
            journal.close(conn, ended)
        except Exception:  # health: allow BLE001 -- bookkeeping only; an unmarked request is read again next tick
            logger.exception("kanban: could not mark %d ended spend review requests", len(ended))
    return due


def start_due(conn: sqlite3.Connection, *, now: Optional[int] = None) -> list[str]:
    """Queue the backlog and start every due review this process has room for. Returns started task ids."""
    from hermes_cli.kanban_wake_check import foreign_ids
    from hermes_cli import kanban_spend_review_request as journal
    from hermes_cli import kanban_home_command as home
    cfg = settings()
    if not cfg[0]:
        return []
    now = int(time.time()) if now is None else int(now)
    skip = foreign_ids(conn)
    queue_backlog(conn, now=now, cfg=cfg, skip=skip)
    _THREADS[:] = [t for t in _THREADS if t.is_alive()]  # a long-lived dispatcher keeps only running reviews
    db, started = _db_path(conn), []
    for task_id, episode, attempts in _due(conn, now, skip):
        from hermes_cli.kanban_spend_caused_review import CAUSES, effective_cause
        from hermes_cli.kanban_spend_decision import strict_episode as pending_episode
        try:
            stop = pending_episode(conn, task_id)
            cause = effective_cause(conn, task_id, stop) if stop else None
            if cause and cause not in CAUSES and not journal.get(conn, task_id, episode):
                # Exclusions retire custody, never retry work. Frozen Board requests
                # still reconcile their exact receipt instead of losing custody.
                escalate(conn, task_id, episode, f"{cause} stops are excluded from spend review; hold retained")
                continue
            frozen = journal.get(conn, task_id, episode)
            if journal.waiting_for_custody(conn, frozen):
                continue  # no model/submission retry while only the prerequisite is frozen
            if frozen and frozen.get('capture_pending'):
                # Bind under the writer BEFORE consuming another STARTED attempt.
                # A target that refreezes after the read must remain a no-send wait.
                frozen = journal.capture_deferred(conn, task_id, episode)
            if frozen and attempts >= journal.MAX_RECONCILE_ATTEMPTS:
                journal.escalate_unconfirmed(conn, task_id, episode)
                continue
            if attempts >= MAX_ATTEMPTS and not frozen:
                escalate(conn, task_id, episode, f"the spend reviewer did not finish after {attempts} attempts")
                continue
        except home.Pending:
            continue  # target/source custody raced selection; no STARTED charge
        except Exception:  # health: allow BLE001 -- per-card boundary; this hold is retained, siblings proceed
            logger.exception("kanban: spend review not started for %s; hold retained", task_id)
            continue
        with _LOCK:
            if len(_INFLIGHT) >= MAX_CONCURRENT:
                continue  # later excluded stops still need model-free retirement
            if (db, task_id) in _INFLIGHT:
                continue
            _INFLIGHT.add((db, task_id))
        if _start_reserved(conn, db, task_id, episode, attempts, now):
            started.append(task_id)
    return started


def _start_reserved(conn, db: str, task_id: str, episode: str, attempts: int, now: int) -> bool:
    """Transfer the reserved slot to the target, or cancel it even on dispatch write contention."""
    from hermes_cli import kanban_db as kb
    from hermes_cli.kanban_home_transfer import frozen as home_frozen
    entered = cancelled = handed_off = False
    thread = None

    def target():
        nonlocal entered
        with _LOCK:
            if cancelled:
                return  # start may raise while a native thread is still waiting to enter
            entered = True
        _run(db, task_id, episode)

    try:
        with kb.write_txn(conn):
            if home_frozen(conn, task_id):
                return False  # finally releases the unstarted reservation
            kb._append_event(conn, task_id, STARTED, {"episode": episode, "attempt": attempts + 1,
                                                      "deadline": now + LEASE_SECONDS})
        thread = threading.Thread(target=contextvars.copy_context().run, args=(target,),
                                  name=f"spend-review-{task_id}", daemon=True)
        thread.start()
        handed_off = True
        return True
    finally:
        with _LOCK:
            if not handed_off and not entered:
                cancelled = True
                _INFLIGHT.discard((db, task_id))
            elif thread is not None:
                # An interrupted start does not revoke a target already doing work.
                _THREADS.append(thread)


def wait_for_reviews(timeout: float = TIMEOUT + 30) -> None:
    """A one-shot dispatch process waits for the reviews it started; its exit would kill their threads."""
    deadline = time.monotonic() + timeout
    while _THREADS:
        thread = _THREADS.pop()
        thread.join(max(0.0, deadline - time.monotonic()))


def _run(db: str, task_id: str, episode: str) -> None:
    from pathlib import Path
    from hermes_cli import kanban_db_connect as kbc
    from hermes_cli.kanban_hub_admission import _owner_scope
    try:
        with _owner_scope(), kbc.connect_closing(Path(db)) as conn:
            review(conn, task_id, episode)
    except Exception:  # health: allow BLE001 -- the lease expires and the next tick retries or escalates
        logger.exception("kanban: spend review of %s failed; the lease will retry it", task_id)
    finally:
        with _LOCK:
            _INFLIGHT.discard((db, task_id))


# --- the review ----------------------------------------------------------------------------------------------------

def _clip(value: Any, limit: int = _TEXT_MAX) -> str:
    text = str(value or "").strip()
    return text if len(text) <= limit else text[:limit - 1] + "…"


def _norm(text: str) -> str:
    return re.sub(r"\s+", " ", text or "").strip().lower()


_SYSTEM_AUTHORS = frozenset({AUTHOR, "kanban-spend-budget"})


def context(conn: sqlite3.Connection, task_id: str, episode: str) -> Optional[dict]:
    """What the judge reads, and the window text a progress quote must come from."""
    from hermes_cli import kanban_db as kb
    from hermes_cli import kanban_spend_decision as decision
    try:
        task, stop = kb.get_task(conn, task_id), decision.strict_episode(conn, task_id)
    except decision.MalformedStop:
        return None  # nothing the judge may read: the review is moot and the hold retained
    if task is None or episode_of(stop) != episode:
        return None
    payload = _payload(stop["payload"])
    since = int(payload.get("since") or 0)
    runs = [{"outcome": r[0], "summary": _clip(r[1])} for r in conn.execute(
        "SELECT outcome, summary FROM task_runs WHERE task_id = ? AND started_at >= ? ORDER BY id DESC LIMIT 8",
        (task_id, since)).fetchall()][::-1]
    comments = [{"author": r[0], "body": _clip(r[1]), "in_window": r[2] >= since} for r in conn.execute(
        "SELECT author, body, created_at FROM task_comments WHERE task_id = ? ORDER BY id DESC LIMIT 12",
        (task_id,)).fetchall()][::-1]
    corpus = [r["summary"] for r in runs] + [c["body"] for c in comments
                                               if c["in_window"] and c["author"] not in _SYSTEM_AUTHORS]
    allowance = int((payload.get("limits") or {}).get("runs") or 0)
    from hermes_cli.kanban_spend_caused_review import enrich
    return enrich(conn, task_id, stop, {"task_id": task_id, "title": task.title, "body": _clip(task.body, 4000),
            "stop": {"limit": payload.get("limit"), "runs_spent": payload.get("runs"), "allowance": allowance,
                     "reason": payload.get("reason")},
            "runs": runs, "comments": comments, "_corpus": _norm("\n".join(corpus)), "_cap": _cap(allowance)})


def _cap(allowance: int) -> int:
    from hermes_cli.kanban_spend_promote import MAX_RUNS
    from hermes_cli.kanban_spend_budget import DEFAULT_RUNS
    return max(1, min(allowance or DEFAULT_RUNS, MAX_RUNS))


PROMPT = """You review a Kanban card whose spend budget just ran out. An agent works the card in runs; the budget
stops it after a set number of runs so a looping card cannot burn money. Decide whether it gets more runs now.

Grant when the stopped window shows concrete progress toward the card's goal (a fix landed or a PR moved, new
evidence was gathered, a phase finished, a reviewed plan is being followed) and the next step is clear and bounded.
Waiting for something external (CI, a deploy, a review) is fine when the card parks between checks.
Escalate when the runs repeat the same state without new evidence, loop on the same error, keep asking the same
question, or the work looks out of scope, unsafe or pointless; the owner then decides.

Answer with JSON only:
{"decision": "grant" | "escalate",
 "runs": <integer 1..CAP, the runs the next step needs; omit when escalating>,
 "progress_quote": "<when granting: at least 30 characters copied verbatim from a run summary or comment in
                    this window that shows the progress>",
 "reason": "<one or two plain sentences for the card's owner>"}"""


def judge(ctx: dict) -> Optional[dict]:
    """One subscription call bounded end to end by ``TIMEOUT``, route and credential resolution included.

    Model-neutral: the judge asks for ``ROUTE_CLASS`` and the managed subscription registry allocates any
    eligible route of that class. Subscription-only holds before the paid invocation: with managed routing
    off (``model_routing.enforce_subscription_only``) no call is made, and under it class allocation
    (``eligible_routes``) offers only subscription routes and the auxiliary transmit fence
    (``verify_managed_auxiliary``) refuses anything else. The answer is accepted only from a route the
    registry still lists as an eligible subscription member of that class (``verify_selected_route``).
    None when it is unavailable, late, routed anywhere but such a route, or not JSON."""
    from agent import auxiliary_client as aux
    from agent.model_routing import ModelRoutingError
    from agent.model_routing_managed import managed_config, verify_selected_route
    from hermes_cli.kanban_hub_admission import _bounded, _owner_scope
    from hermes_cli.kanban_spend_caused_review import PROMPT as CAUSED_PROMPT
    prompt = CAUSED_PROMPT if ctx.get("cause") or ctx.get("_canonical") else PROMPT
    user = {k: v for k, v in ctx.items() if not k.startswith("_")}
    route: dict = {}
    managed: dict = {}
    deadline = time.monotonic() + TIMEOUT

    def ask():
        config = managed_config()
        if config is None:
            return False  # no subscription-only fence on this host: never invoke
        managed["config"] = config
        with aux.aux_stream_deadline(deadline):
            return aux.call_llm(
                task="kanban_spend_review", model=ROUTE_CLASS, timeout=TIMEOUT, max_tokens=800,
                temperature=0, route_info=route,
                messages=[{"role": "system", "content": prompt.replace("CAP", str(ctx["_cap"]))},
                          {"role": "user", "content": json.dumps(user, ensure_ascii=False)}])

    with _owner_scope():
        response = _bounded(ask, deadline)
    if response is False:
        logger.warning("kanban: spend review needs managed subscription-only routing; escalating")
        return None
    if response is None:
        logger.warning("kanban: spend review judge did not answer within %ss; escalating", TIMEOUT)
        return None
    try:
        if (route.get("billing_group") != "subscription"
                or route.get("requested_class") != ROUTE_CLASS.removeprefix("class:")):
            raise ModelRoutingError("not a subscription route of the judge class")
        verify_selected_route(route.get("model"), route.get("provider"), route, managed["config"])
    except ModelRoutingError as exc:
        logger.warning("kanban: spend review route %s is not an eligible subscription route (%s); escalating",
                       route, exc)
        return None
    return parse(response.choices[0].message.content)


def parse(content: Any) -> Optional[dict]:
    match = re.search(r"\{[\s\S]*\}", str(content or ""))
    data = _payload(match.group(0)) if match else {}
    return data if data.get("decision") in ("grant", "escalate", "release", "wait_on", "archive") else None


def check_grant(verdict: dict, ctx: dict) -> tuple[Optional[int], str]:
    """(runs, '') for a grant code accepts, else (None, why it escalates)."""
    runs = verdict.get("runs")
    if not isinstance(runs, int) or isinstance(runs, bool) or not 1 <= runs <= ctx["_cap"]:
        return None, f"it asked for {runs!r} runs, outside 1..{ctx['_cap']}"
    quote = _norm(str(verdict.get("progress_quote") or ""))
    if len(quote) < QUOTE_MIN or quote not in ctx["_corpus"]:
        return None, "it cited no verbatim progress from this window's runs or comments"
    if not str(verdict.get("reason") or "").strip():
        return None, "it gave no reason"
    return runs, ""


def review(conn: sqlite3.Connection, task_id: str, episode: str) -> str:
    """Judge one stop and apply the verdict. Returns ``granted``, ``escalated`` or ``moot``."""
    from hermes_cli.kanban_home_transfer import frozen
    if frozen(conn, task_id):
        return "moot"
    from hermes_cli import kanban_spend_review_request as journal
    if journal.get(conn, task_id, episode):
        from hermes_cli.kanban_spend_caused_review import review as reconcile
        return reconcile(conn, task_id, episode, None, None)
    ctx = context(conn, task_id, episode)
    if ctx is None or state(conn, task_id, episode) != STARTED:
        return "moot"
    from hermes_cli.kanban_spend_caused_review import CAUSES
    if ctx.get("cause") and ctx["cause"] not in CAUSES:
        return escalate(conn, task_id, episode, f"{ctx['cause']} stops are excluded from spend review; hold retained")
    try:
        verdict = judge(ctx)
    except Exception as exc:  # health: allow BLE001 -- an unavailable judge escalates, never grants
        logger.warning("kanban: spend review judge failed for %s: %s", task_id, exc, exc_info=True)
        verdict = None
    if verdict is None:
        return escalate(conn, task_id, episode, "the reviewer model was unavailable")
    if ctx.get("cause") or ctx.get("_canonical"):
        from hermes_cli.kanban_spend_caused_review import review as caused_review
        return caused_review(conn, task_id, episode, verdict, ctx)
    if verdict["decision"] == "grant":
        runs, why = check_grant(verdict, ctx)
        if runs is not None:
            refusal = grant(conn, task_id, episode, runs, str(verdict["reason"]).strip(),
                            str(verdict.get("progress_quote")))
            if refusal is None:
                return "granted"
            why = refusal
        return escalate(conn, task_id, episode, f"the reviewer's grant was refused: {why}",
                        recommendation=str(verdict.get("reason") or ""))
    return escalate(conn, task_id, episode, str(verdict.get("reason") or "the reviewer escalated"))


def _human_after_stop(conn: sqlite3.Connection, task_id: str, stop: dict) -> bool:
    """Use portable event ordering for both queue admission and the final writer fence."""
    from hermes_cli.kanban_sync_divergence import _event_order
    after = _event_order(stop)
    return any(_event_order(dict(ev)) > after for ev in conn.execute(
        "SELECT * FROM task_events WHERE task_id = ? AND kind = 'commented' AND json_valid(payload) "
        "AND (json_extract(payload, '$.writer_kind') = 'human' "
        "OR json_extract(payload, '$.relayed_human') IS NOT NULL)", (task_id,)))


def _refusal(conn: sqlite3.Connection, task_id: str, episode: str) -> Optional[str]:
    """Inside the write transaction: why this stop can no longer be granted by the reviewer."""
    from hermes_cli import kanban_db as kb
    from hermes_cli import kanban_spend_decision as decision
    from hermes_cli.kanban_continuation import HUMAN_BLOCK_KINDS
    from hermes_cli.kanban_sync_divergence import _event_order
    from hermes_cli.kanban_wake_check import foreign_copy
    from hermes_cli.kanban_home_transfer import frozen
    if frozen(conn, task_id):
        return "home transfer owns this card; spend grant deferred"
    row = conn.execute("SELECT status, human_request, block_kind FROM tasks WHERE id = ?", (task_id,)).fetchone()
    try:
        stop = decision.strict_episode(conn, task_id)
    except decision.MalformedStop:
        return "the stop's cause is malformed; hold retained"
    if row is None or stop is None or row[0] != "triage" or episode_of(stop) != episode or state(conn, task_id, episode) != STARTED:
        return "the stop was decided or changed while the reviewer read it"
    enabled, max_grants = settings()
    if not enabled:
        return "the reviewer was turned off while it read the stop"
    if foreign_copy(conn, task_id):
        return "the card is no longer owned by this gateway"
    if consecutive_grants(conn, task_id) >= max_grants:
        return "the consecutive reviewer grant cap was reached"
    if row[1] or row[2] in HUMAN_BLOCK_KINDS:
        return "the card waits on a human"
    from hermes_cli.kanban_spend_caused_review import effective_cause
    if effective_cause(conn, task_id, stop) or decision.execution_restricted(conn, task_id) or decision.execution_refusal(conn, task_id):
        return "the stop is a scope or safety stop"
    if _disposed(conn, task_id, episode):
        return "a closed decision card already disposed of the stop"
    after = _event_order(stop)
    history = [dict(ev) for ev in conn.execute(
        "SELECT * FROM task_events WHERE task_id = ? AND kind IN ('spend_budget_set', 'promoted_manual')",
        (task_id,))]
    if any(ev["kind"] == 'spend_budget_set' and _event_order(ev) > after for ev in history):
        return "a budget decision was recorded after the stop; the owner decides its promotion"
    promotions = [ev for ev in history if ev["kind"] == 'promoted_manual' and _event_order(ev) < after]
    if promotions:
        promoted = max(promotions, key=_event_order)
        # Integer timestamps cannot order a run against a promotion in the same second.
        # Fail closed on either side of that ambiguity; only a strictly later start is evidence.
        if not conn.execute("SELECT 1 FROM task_runs WHERE task_id = ? AND started_at > ? AND started_at <= ? "
                            "LIMIT 1", (task_id, promoted["created_at"], stop["created_at"])).fetchone():
            return "the card returned to triage after promotion with zero new runs; the owner must reconcile it"
    if _human_after_stop(conn, task_id, stop):
        return "a human commented after the stop"
    if [p for p, st in kb.parent_states(conn, task_id) if st not in ("done", "archived")]:
        return "the card has open parents"
    return None


def grant(conn: sqlite3.Connection, task_id: str, episode: str, runs: int, reason: str, quote: str) -> Optional[str]:
    """Promote with a fresh window of exactly ``runs`` runs, as the decision card's promotion does."""
    from hermes_cli import kanban_db as kb
    from hermes_cli import kanban_spend_budget as ksb
    from hermes_cli.kanban_spend_promote import WINDOW_KEY
    from hermes_cli import kanban_db_sync as sync
    if sync.sync_state(conn):
        return "synced reviewer grants require the canonical fixed-ten Board operation"
    with kb.write_txn(conn):
        if why := _refusal(conn, task_id, episode):
            return why
        prior = ksb.card_override(conn, task_id) or {}
        if conn.execute("UPDATE tasks SET status = 'ready' WHERE id = ? AND status = 'triage'",
                        (task_id,)).rowcount != 1:
            raise RuntimeError(f"{task_id} left triage inside the spend review transaction")
        cid = kb.add_comment(conn, task_id, AUTHOR,
                             f"Spend reviewer granted {runs} more run(s) in a fresh window (stop {episode}): {reason}\n"
                             f"Progress it cited: \"{_clip(quote, 400)}\"", system=True)
        note = conn.execute("SELECT * FROM task_comments WHERE id=?", (cid,)).fetchone()
        reference = {"comment_id": cid, "author": AUTHOR}
        if 'uid' in note.keys() and note['uid']:
            reference['comment_uid'] = note['uid']
        kb._append_event(conn, task_id, ksb.OVERRIDE_EVENT, {
            "runs": runs, "cache_read_tokens": ksb._limit_value(prior.get("cache_read_tokens")),
            "by": AUTHOR, "reason": reason, "episode": episode, "decision_comment": reference,
            **ksb.carried(prior)})
        kb._append_event(conn, task_id, "promoted_manual", {
            "actor": AUTHOR, "reason": reason, "from_status": "triage",
            WINDOW_KEY: {"runs": runs, "episode": episode, "decision": "spend_review"}})
        kb._append_event(conn, task_id, GRANTED, {"episode": episode, "runs": runs, "reason": reason,
                                                  "progress_quote": _clip(quote, 400)})
    _close_decision_card(conn, task_id, episode, runs)
    return None


def _close_decision_card(conn: sqlite3.Connection, task_id: str, episode: str, runs: int) -> None:
    from hermes_cli import kanban_db as kb
    from hermes_cli.kanban_spend_decision import episode_route
    route = episode_route(conn, task_id, episode)
    if not route or route.get("kind") != "supervisor":
        return
    try:
        kb.archive_task(conn, route["task_id"], comment=(
            AUTHOR, f"Decided by the spend reviewer: {task_id} was granted {runs} more run(s) for stop {episode}."))
    except Exception:  # health: allow BLE001 -- the grant stands; the open decision card finds its source promoted
        logger.warning("kanban: spend reviewer granted %s but could not archive decision card %s",
                       task_id, route["task_id"], exc_info=True)


def escalate(conn: sqlite3.Connection, task_id: str, episode: str, reason: str, *, recommendation: str = "") -> str:
    """Record why the reviewer did not grant, then route the stop the usual way (chat or decision card)."""
    from hermes_cli import kanban_db as kb
    from hermes_cli import kanban_spend_decision as decision
    with kb.write_txn(conn):
        from hermes_cli.kanban_home_transfer import frozen
        if frozen(conn, task_id) or _current_episode(conn, task_id) != episode or state(conn, task_id, episode) not in (QUEUED, STARTED):
            return "moot"
        kb._append_event(conn, task_id, ESCALATED, {"episode": episode, "reason": _clip(reason, 600),
                                                    "recommendation": _clip(recommendation, 600)})
        note = f"Spend reviewer did not grant more runs (stop {episode}): {_clip(reason, 600)}"
        if recommendation and recommendation != reason:
            note += f"\nIts read: {_clip(recommendation, 600)}"
        kb.add_comment(conn, task_id, AUTHOR, note + "\nThe owner decides: raise the budget and promote, "
                       "re-scope, or archive.", system=True)
    decision.safe_ensure_producer(conn, task_id)
    return "escalated"
