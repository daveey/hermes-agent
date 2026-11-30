"""No parked card stays invisible: a stranded park gets one generated human ask per park episode. [daveey]

Owner decision (2026-11-22): every parked card (``triage``/``blocked``) is either red somewhere (a valid
``human_request``, shown on every chat it is linked to) or has a live owner. 61 hub cards sat in triage with neither:
spend stops routed to chats that had ended, supervisor decision cards that completed while the source stayed parked,
cards created straight into triage, transient re-kinds and containment holds.

``sweep_stranded_parks`` runs from the dispatcher's parked-card sweeps (``kanban_block_policy.sweep_blocked_cards``).
A card on this gateway's own board that has been parked longer than ``kanban.stranded_park_seconds`` with no valid
request and no live owner gets, once per park episode, a generated approval request (promote / archive / re-scope),
an optional binding to the triage desk chat (``kanban.triage_owner_chat``) and a ``stranded_park_escalated`` event.

The park episode starts at the newest park-entry event (``PARK_ENTRY_EVENTS``), never at the newest event of any
kind: a comment does not reset the clock. A live owner is an unreleased chat link whose chat is live
(``chat_live``) or an open spend-decision supervisor card for the card's current spend episode. A live chat that
cannot release a human-only stop (``kanban_release_offer.human_only``: the Board's reviewer allowance refuses every
agent release) owns nothing it can act on: that card gets the stamped Release / Don't offer at once instead.
"""
from __future__ import annotations

import json
import logging
import sqlite3
import time
from pathlib import Path
from typing import Any, Optional

logger = logging.getLogger(__name__)

EVENT = "stranded_park_escalated"
PARKED = ("triage", "blocked")
CLOSED = ("done", "archived")
# ``containment_episode`` is a tasks column, not an event kind; the containment hold's own event is ``contained``.
# Both are listed so a future event of either name opens an episode.
PARK_ENTRY_EVENTS = (
    "blocked", "gave_up", "spend_budget_triaged", "spend_budget_held", "decision_retained", "safety_refused",
    "no_progress_escalated", "agent_block_escalated", "ask_rechecked", "supervisor_escalated",
    "block_loop_detected", "containment_episode", "contained", "created",
)
DEFAULT_PARK_SECONDS = 7200
DEFAULT_OWNER_IDLE_SECONDS = 86400
DEFAULT_SWEEP_INTERVAL_SECONDS = 300
# How long a park waits for the stale-triage sweep before this backstop escalates it anyway: a card that keeps
# getting events (comments) is never idle enough for that sweep, and it only runs while the dispatcher may spawn.
DEFAULT_STALE_DEFER_SECONDS = 21600
SHEPHERD_KIND = "shepherd"
_SPEND_KEYS = ("limit", "runs", "runs_with_usage", "cost_usd")


# --- settings ------------------------------------------------------------------------------------------------------

def _seconds(value: Any, default: int) -> int:
    if isinstance(value, bool):
        return default
    try:
        out = int(value)
    except (TypeError, ValueError):
        return default
    return out if out > 0 else default


def settings(cfg: Optional[dict] = None) -> tuple[int, int, str, int, int]:
    """``(stranded_park_seconds, stranded_owner_idle_seconds, triage_owner_chat, stranded_sweep_interval_seconds,
    stranded_stale_defer_seconds)`` from ``cfg`` (the full config dict) or the on-disk config."""
    if cfg is None:
        try:
            from hermes_cli.config import load_config_readonly
            cfg = load_config_readonly() or {}
        except Exception:  # health: allow BLE001 -- unreadable config: the defaults keep the backstop running
            logger.warning("kanban: stranded-park sweep could not read config; using defaults", exc_info=True)
            cfg = {}
    kanban = (cfg.get("kanban") if isinstance(cfg, dict) else None) or {}
    desk = kanban.get("triage_owner_chat")
    return (_seconds(kanban.get("stranded_park_seconds"), DEFAULT_PARK_SECONDS),
            _seconds(kanban.get("stranded_owner_idle_seconds"), DEFAULT_OWNER_IDLE_SECONDS),
            desk.strip() if isinstance(desk, str) else "",
            _seconds(kanban.get("stranded_sweep_interval_seconds"), DEFAULT_SWEEP_INTERVAL_SECONDS),
            _seconds(kanban.get("stranded_stale_defer_seconds"), DEFAULT_STALE_DEFER_SECONDS))


# --- chat liveness -------------------------------------------------------------------------------------------------

def _open_store(path: Path) -> sqlite3.Connection:
    from hermes_cli import kanban_lockguard
    db = kanban_lockguard.connect(f"file:{path}?mode=ro", uri=True, timeout=1)
    db.row_factory = sqlite3.Row
    return db


class Liveness:
    """Chat liveness answers for one pass (a sweep, a producer call): each ``state.db`` is opened at most once and
    each ``(profile, session)`` is judged at most once. Use as a context manager; ``close`` releases the stores."""

    def __init__(self, *, now: Optional[int] = None, idle: Optional[int] = None):
        self.now = int(now if now is not None else time.time())
        self.idle = DEFAULT_OWNER_IDLE_SECONDS if idle is None else int(idle)
        self._dbs: dict[str, Optional[sqlite3.Connection]] = {}
        self._answers: dict[tuple, bool] = {}

    def __enter__(self) -> Liveness:
        return self

    def __exit__(self, *exc) -> None:
        self.close()

    def close(self) -> None:
        for db in self._dbs.values():
            if db is not None:
                db.close()
        self._dbs.clear()

    def _db(self, path: Path) -> Optional[sqlite3.Connection]:
        key = str(path)
        if key not in self._dbs:
            try:
                self._dbs[key] = _open_store(path)
            except (sqlite3.Error, OSError) as exc:
                logger.info("kanban: stranded-park liveness cannot read %s (%s)", path, exc)
                self._dbs[key] = None
        return self._dbs[key]

    def _state(self, path: Path, session: str):
        """True (live) / False (archived, auto-archived, hidden, or ended and idle past ``idle``) for a session found
        in ``path`` (its compression tip); ``"missing"`` when absent; None when the store is unreadable."""
        from hermes_cli.kanban_origin_adapter import _resolve_session

        db = self._db(path)
        if db is None:
            return None
        try:
            tip = _resolve_session(path, session, db)
            row = db.execute("SELECT * FROM sessions WHERE id=?", (tip,)).fetchone()
        except ValueError as exc:
            return "missing" if str(exc) == "origin_session_missing" else None
        except sqlite3.Error:
            return None
        if row is None:
            return "missing"
        data = dict(row)
        if any(data.get(flag) for flag in ("archived", "auto_archived", "hidden")):
            return False
        if data.get("ended_at") is None:
            return True
        # ``ended_at`` alone is no death: a CLI chat closed with end_reason cli_close resumes in Desktop.
        last = data.get("last_activity_at")
        last = data.get("ended_at") if last is None else last
        try:
            return self.now - float(last) <= self.idle
        except (TypeError, ValueError):
            return True

    def live(self, profile: Optional[str], session: str) -> bool:
        """Is this gateway's chat ``session`` live? Dead only when every readable store that could hold it says so
        (or none holds it); an unknown profile, a missing or unreadable store is never proof of death."""
        key = (profile, session)
        if key not in self._answers:
            self._answers[key] = self._judge(profile, session)
        return self._answers[key]

    def _judge(self, profile: Optional[str], session: str) -> bool:
        stores = _stores(profile)
        if stores is None:
            return True
        readable = False
        for path in stores:
            if not path.exists():
                continue
            state = self._state(path, session)
            if state is None:
                return True
            readable = True
            if state is True:
                return True
        return not readable


def _stores(profile: Optional[str]) -> Optional[list[Path]]:
    from hermes_cli.kanban_repin_owner import _local_stores
    if not profile:
        return _local_stores()
    from hermes_constants import get_hermes_home
    from hermes_cli.profiles import get_active_profile_name, get_profile_dir
    try:
        home = get_hermes_home() if profile == get_active_profile_name() else get_profile_dir(profile)
    except (OSError, ValueError):
        return None
    return [Path(home) / "state.db"]


def chat_live(profile: Optional[str], session: str, *, now: Optional[int] = None,
              idle: Optional[int] = None) -> bool:
    """One-off :meth:`Liveness.live`."""
    with Liveness(now=now, idle=idle) as liveness:
        return liveness.live(profile, session)


def local_chat_dead(gateway: str, profile: Optional[str], session: str, *, own: str,
                    liveness: Liveness) -> bool:
    """A chat of this gateway proven dead by the liveness rule. Another gateway's chat cannot be checked here."""
    return bool(own) and gateway == own and not liveness.live(profile, session)


# --- ownership -----------------------------------------------------------------------------------------------------

def _live_chat(conn: sqlite3.Connection, task_id: str, *, own: str, liveness: Liveness) -> Optional[str]:
    from hermes_cli.kanban_creator_chats import _chat_links
    from hermes_cli.kanban_db_notify import is_headless_session
    from hermes_cli.kanban_placement import is_placeholder_session

    if not conn.execute("SELECT 1 FROM sqlite_master WHERE name='task_chat_links'").fetchone():
        return None
    for link in _chat_links(conn, task_id):
        gw, profile, session = link["chat_gateway"], link["chat_profile"], link["chat_session"]
        chat_id = f"{gw}/{profile or 'default'}/{session}"
        if is_placeholder_session(session) or is_headless_session(chat_id):
            continue
        if gw != own or liveness.live(profile, session):
            return chat_id
    return None


def open_decision_card(conn: sqlite3.Connection, task_id: str) -> Optional[str]:
    """The open spend-decision supervisor card of the card's current spend episode, if any. A done one is no owner:
    its decision did not release the source."""
    from hermes_cli.kanban_spend_decision import NOTICE, pending_episode

    stop = pending_episode(conn, task_id)
    if stop is None:
        return None
    episode = stop.get("uid") or str(stop["id"])
    row = conn.execute(
        "SELECT payload FROM task_events WHERE task_id=? AND kind=? AND json_valid(payload) "
        "AND json_extract(payload,'$.episode')=? ORDER BY id DESC LIMIT 1", (task_id, NOTICE, episode)).fetchone()
    producer = _payload(row[0]).get("producer") if row else None
    if not isinstance(producer, dict) or producer.get("kind") != "supervisor" or not producer.get("task_id"):
        return None
    sup = conn.execute("SELECT status FROM tasks WHERE id=?", (producer["task_id"],)).fetchone()
    return producer["task_id"] if sup is not None and sup[0] not in CLOSED else None


def live_owner(conn: sqlite3.Connection, task_id: str, *, own: str, liveness: Liveness) -> Optional[str]:
    """What owns this parked card (``"<gw>/<profile>/<session>"`` or ``"supervisor <id>"``), else None."""
    chat = _live_chat(conn, task_id, own=own, liveness=liveness)
    if chat:
        return chat
    sup = open_decision_card(conn, task_id)
    return f"supervisor {sup}" if sup else None


# --- park episode --------------------------------------------------------------------------------------------------

HUMAN_ONLY_NOTE = ("A live owner holds this card, but its stop is human-only: the Board's ten fresh-lease reviewer "
                   "allowance is exhausted and an agent release refuses it (allowance_exhausted)")


CACHE_LIMIT_NOTE = ("A live owner holds this card, but its stop is human-only: its cache-read limit is used up and an agent "
                    "release may not raise a limit a person may have set (budget_limit_in_force)")


def human_only_stop(conn: sqlite3.Connection, task_id: str) -> Optional[str]:
    """Why the card's pending stop is one no owner agent can lift, else None. It is held on its own pending
    spend/scope stop and every agent release refuses it while a human release would go through:
    - the Board's reviewer allowance is its budget and the Board reports it active with no fresh lease left
      (``allowance_exhausted`` from ``kanban_release._board_allowance``), or
    - its cache-read limit is reached in the current window and an agent may not raise it
      (``budget_limit_in_force`` from ``kanban_release._budget_plan``), and any Board allowance reads active.
    A live owner then owns nothing a release could act on, so it must not suppress the human release offer.
    At most one authenticated Board read, outside any transaction; an unknown, unreadable or invalidated Board
    answer is not classified here: unreadable refuses; invalidated needs a verified owner instruction or human."""
    from hermes_cli import kanban_allowance_observation as observation
    from hermes_cli import kanban_release
    from hermes_cli import kanban_spend_allowance as allowance
    if conn.in_transaction or kanban_release.held(conn, task_id) != task_id:
        return None
    if allowance.history(conn, task_id):
        seen = observation.board_state(conn, task_id)
        if not isinstance(seen, dict) or (seen and seen.get("state") != "active"):
            return None
        if allowance.state(conn, task_id) == allowance.BOARD and seen.get("remaining") == 0:
            return HUMAN_ONLY_NOTE
    return CACHE_LIMIT_NOTE if kanban_release.agent_cache_limit_in_force(conn, task_id) else None


def _payload(raw: Any) -> dict:
    try:
        data = json.loads(raw) if raw else {}
    except (TypeError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def park_entry(conn: sqlite3.Connection, task_id: str) -> Optional[dict]:
    """The newest park-entry event (``{id, kind, payload, created_at}``); ``created`` counts only for a card created
    parked."""
    marks = ",".join("?" for _ in PARK_ENTRY_EVENTS)
    for row in conn.execute(f"SELECT id, kind, payload, created_at FROM task_events WHERE task_id=? "
                            f"AND kind IN ({marks}) ORDER BY id DESC", (task_id, *PARK_ENTRY_EVENTS)):
        payload = _payload(row[2])
        if row[1] == "created" and payload.get("status") not in PARKED:
            continue
        return {"id": int(row[0]), "kind": row[1], "payload": payload, "created_at": int(row[3] or 0)}
    return None


def _reason(entry: Optional[dict]) -> str:
    if entry is None:
        return "no park event recorded"
    data = entry["payload"]
    from hermes_cli.kanban_stranded_brief import reason
    why = data.get("reason") or data.get("error") or reason(entry)
    return f"{entry['kind']}: {' '.join(str(why).split())[:300]}"


def _evidence(entry: Optional[dict], owner_note: str) -> str:
    parts = [f"Park-entry event {_reason(entry)}"]
    data = entry["payload"] if entry else {}
    spend = [f"{k}={data[k]}" for k in _SPEND_KEYS if data.get(k) is not None]
    if spend:
        parts.append("spend " + ", ".join(spend))
    parts.append(owner_note)
    return ". ".join(parts) + "."


def _armed_wake(conn: sqlite3.Connection, task_id: str) -> bool:
    from hermes_cli.kanban_wake_check import get_state
    return get_state(conn, task_id) is not None


def _dependency_open(conn: sqlite3.Connection, task_id: str) -> bool:
    return conn.execute(
        "SELECT 1 FROM task_links l LEFT JOIN tasks p ON p.id = l.parent_id WHERE l.child_id=? "
        "AND COALESCE(p.status, '') NOT IN ('done','archived') LIMIT 1", (task_id,)).fetchone() is not None


def _leased(row: dict, now: int) -> bool:
    if row.get("current_run_id") is not None or row.get("claim_lock"):
        return True
    expires = row.get("lease_expires")
    return bool(row.get("lease_holder")) and (expires is None or int(expires) > now)


def _agent_owned(conn: sqlite3.Connection, task_id: str, *, age: int, defer: int) -> bool:
    """An agent route still owns the park: its open kernel recovery card (continuation_exhausted or
    goal_unachievable), an enforced lane gate, or the stale-triage sweep that will release it. Escalating these
    would turn agent work into a human ask (a recovery card's resume then refuses with human_gate, and the
    requester skips a card with a human_request). A judged goal hold whose recovery card is done owns nothing:
    ``kanban_goal_recovery.current_park`` stays true after recovery ends and that card's brief leaves the source
    parked, so only this escalation surfaces it. The stale-triage sweep is waited for only while the park episode
    is younger than ``defer`` (``kanban.stranded_stale_defer_seconds``): it never releases a card that keeps
    getting events, and it only runs while the dispatcher may spawn."""
    from hermes_cli.kanban_lanes import gate_refusal
    from hermes_cli.kanban_resume_requester import open_recovery_card
    from hermes_cli.kanban_triage_sweep import awaiting_stale_sweep
    return bool(open_recovery_card(conn, task_id) or gate_refusal(conn, task_id)
                or (age < defer and awaiting_stale_sweep(conn, task_id)))


def _excluded(conn: sqlite3.Connection, row: dict, now: int, *, age: int, defer: int) -> bool:
    from hermes_cli.kanban_open_asks import card_is_open_human_ask
    tid, kind = row["id"], row.get("block_kind")
    if _leased(row, now) or card_is_open_human_ask(row["status"], kind, row.get("human_request")):
        return True
    if kind in ("time", "lane_gate") or (kind == "dependency" and _dependency_open(conn, tid)):
        return True
    from hermes_cli.kanban_retained_wait import explanation
    if row["status"] == "triage" and explanation(conn, tid, generated_only=False):
        return True  # a retained card its open parent or recorded wait explains owns no ask (t_01a1ee476b0f4c0b)
    from hermes_cli.kanban_spend_decision import dismissed
    if _source_asks(conn, row) or dismissed(conn, tid):
        return True
    return _armed_wake(conn, tid) or _agent_owned(conn, tid, age=age, defer=defer)


_DECISION_KEY = "spend-budget-decision:"


def _source_asks(conn: sqlite3.Connection, row: dict) -> bool:
    """A spend-decision supervisor card whose decision is already asked, already made or owned by a newer card. Its
    source carries an open human ask (promote or archive the source is the decision), the source is gone or no
    longer spend-pending (promoted, archived, done), or another open supervisor is the source's current decision
    card. Escalating the parked supervisor then asked David twice for one stop: the source is
    escalated while ownerless, ``ensure_producer`` opens a new supervisor, that one parks, and it stays parked
    after the source is answered."""
    from hermes_cli.kanban_open_asks import card_is_open_human_ask
    from hermes_cli.kanban_spend_decision import pending
    key = str(row.get("idempotency_key") or "")
    if row.get("created_by") != "kanban-spend-budget" or not key.startswith(_DECISION_KEY):
        return False
    source_id = key[len(_DECISION_KEY):].split(":", 1)[0]
    source = conn.execute("SELECT status, block_kind, human_request FROM tasks WHERE id=?", (source_id,)).fetchone()
    if source is None or source[0] in ("done", "archived") or not pending(conn, source_id):
        return True
    if card_is_open_human_ask(source[0], source[1], source[2]):
        return True
    current = open_decision_card(conn, source_id)  # a leftover from an earlier stop: the current one owns it
    return current is not None and current != row["id"]


def _shared_blocker(entry: Optional[dict]) -> bool:
    """Parked behind a declared shared blocker another card probes (as ``sweep_agent_owned_blocks`` skips)."""
    return bool(entry and entry["payload"].get("blocker_id"))


# --- desk binding --------------------------------------------------------------------------------------------------

def _desk(desk: str, own: str):
    """``(origin, local)`` for the configured triage desk chat, or None."""
    if not desk:
        return None
    from hermes_cli.kanban_origin import OriginError, parse_origin
    from hermes_cli.profiles import get_active_profile_name
    try:
        origin = parse_origin(desk)
    except OriginError:
        logger.warning("kanban: kanban.triage_owner_chat %r is not <gateway>/<profile>/<session>", desk)
        return None
    from hermes_cli.kanban_db_notify import is_headless_session
    from hermes_cli.kanban_placement import is_placeholder_session
    chat_id = f"{origin.gateway}/{origin.profile}/{origin.session}"
    if is_placeholder_session(origin.session) or is_headless_session(chat_id):
        logger.warning("kanban: kanban.triage_owner_chat %r is not an interactive chat; no desk binding", desk)
        return None
    return origin, bool(own) and origin.gateway == own and origin.profile == get_active_profile_name()


def _subscribe_desk(conn: sqlite3.Connection, task_id: str, desk) -> None:
    """Local delivery for the desk chat, inside the escalation txn and before its event, so the subscription's
    cursor includes that event. The same insert as the spend producer's ``bind`` (``add_notify_sub`` opens its own
    write txn and cannot nest); an existing row keeps its provenance. Caller holds the write txn."""
    origin, local = desk
    conn.execute(
        "INSERT OR IGNORE INTO kanban_notify_subs "
        "(task_id,platform,chat_id,thread_id,delivery_mode,delivery_metadata,created_at,last_event_id) "
        "VALUES (?,?,?,'','notify',?,?,(SELECT COALESCE(MAX(id),0) FROM task_events WHERE task_id=?))",
        (task_id, "tui" if local else "hub",
         origin.session if local else f"{origin.gateway}/{origin.profile}/{origin.session}",
         json.dumps({"reason": SHEPHERD_KIND}), int(time.time()), task_id))


def _link_desk(conn: sqlite3.Connection, task_id: str, desk, now: int) -> None:
    """The synced ``shepherd`` link to the desk chat; this gateway's own link carries no profile, as
    ``kanban_chat_links._local_links`` wants it (else reconcile would release it). Caller holds the write txn."""
    from hermes_cli.kanban_chat_links import link_uid
    if not conn.execute("SELECT 1 FROM sqlite_master WHERE name='task_chat_links'").fetchone():
        return
    origin, local = desk
    profile = None if local else origin.profile
    uid = link_uid(task_id, origin.gateway, profile, origin.session, SHEPHERD_KIND)
    conn.execute(
        "INSERT INTO task_chat_links (uid, task_id, chat_gateway, chat_profile, chat_session, kind, released, "
        "created_at) SELECT ?, ?, ?, ?, ?, ?, 0, ? WHERE NOT EXISTS (SELECT 1 FROM task_chat_links WHERE uid = ?)",
        (uid, task_id, origin.gateway, profile, origin.session, SHEPHERD_KIND, now, uid))
    conn.execute("UPDATE task_chat_links SET released = 0 WHERE uid = ? AND released != 0", (uid,))


# --- the sweep -----------------------------------------------------------------------------------------------------

def _request(conn: sqlite3.Connection, row: dict, entry: Optional[dict], age: int, owner_note: str, kind) -> dict:
    """Contextual brief, retaining the existing guarded Unblock/Archive controls."""
    from hermes_cli.kanban_stranded_brief import request
    return request(conn, {**row, 'block_kind': kind}, entry, age, _evidence(entry, owner_note))


def _escalate(conn: sqlite3.Connection, row: dict, entry: Optional[dict], *, now: int, age: int, defer: int,
              desk, contained: bool, human_only: Optional[str] = None) -> bool:
    from hermes_cli import kanban_db as kb
    from hermes_cli.kanban_ask_resolved import store_request
    from hermes_cli.kanban_human_request import NONHUMAN_KINDS

    tid = row["id"]
    desk_chat = f"{desk[0].gateway}/{desk[0].profile}/{desk[0].session}" if desk is not None else None
    from hermes_cli.kanban_home_transfer import frozen
    with kb.write_txn(conn):
        if frozen(conn, tid):
            return False
        fresh = conn.execute("SELECT * FROM tasks WHERE id=?", (tid,)).fetchone()
        if fresh is None:
            return False
        fresh = dict(fresh)
        from hermes_cli.kanban_release_reserved import reconcile
        if reconcile(conn, tid, for_filing=True):
            return False
        if (fresh["status"] not in PARKED or _excluded(conn, _gated(conn, fresh), now, age=age, defer=defer)
                or _escalated(conn, tid, entry)):
            return False
        if human_only and contained:
            return False  # a containment hold keeps it: no release offer, so a live owner keeps the card
        if not contained:
            kind = fresh.get("block_kind")
            if kind in NONHUMAN_KINDS:
                kind = "needs_input"
            filed = _request(conn, fresh, entry, age, human_only or
                             "No unreleased chat link to a live chat and no open spend-decision supervisor card", kind)
            if human_only and not filed.get("release_target"):
                return False  # no release offer to deliver (restricted, or the stop moved): the owner keeps it
            if kind != fresh.get("block_kind"):
                conn.execute("UPDATE tasks SET block_kind = ? WHERE id = ?", (kind, tid))
            store_request(conn, tid, filed)
        if desk is not None:
            _subscribe_desk(conn, tid, desk)
            _link_desk(conn, tid, desk, now)
        kb._append_event(conn, tid, EVENT, {
            "episode_start": entry["created_at"] if entry else int(fresh.get("created_at") or 0),
            "reason": _reason(entry), "desk_chat": desk_chat, "request": not contained,
            # The release offer this sweep stamped on the ask, and the ask's digest, recorded here too: the ask is
            # a synced column any gateway can write, this event's origin is attested (kanban_release._home_filed).
            **(_record(filed) if not contained else {})})
    return True


REFILED = "stranded_park_refiled"  # kanban_release.REFILED: not the escalation kind, so no second desk notice


def _may_offer(conn: sqlite3.Connection, task_id: str) -> bool:
    """Local reads only: a young park is looked at early only when it may be a human-only release."""
    from hermes_cli.kanban_release_offer import candidate
    return candidate(conn, task_id)


def _offer_human_only(conn: sqlite3.Connection, task_id: str, entry: Optional[dict], *, own: str, desk,
                      now: int, owned: bool = False) -> bool:
    """File the stamped Release / Don't ask at once when only a person can release the card (``kanban_release_offer``),
    bound to every chat linked to it and the desk chat; once per park episode. Never releases. ``owned``: a live
    owner chat holds the card (the ask's evidence says why it is offered anyway)."""
    from hermes_cli import kanban_release_offer as offers
    code = offers.human_only(conn, task_id)  # one Board read, outside any transaction
    if code is None:
        return False
    chats = offers.linked_chats(conn, task_id, own=own) + ([desk] if desk is not None else [])
    note = HUMAN_ONLY_NOTE if owned and code == "allowance_exhausted" else None
    try:
        out = offers.file(conn, task_id, code=code, chats=chats, gateway=own, episode_entry=entry, sweep=True, now=now,
                          note=note)
    except offers.OfferRefused as exc:
        logger.info("kanban: no human-only release offer on %s (%s)", task_id, exc.code)
        return False
    return out["outcome"] == "offered"


def _dead_offer(conn: sqlite3.Connection, row: dict) -> bool:
    from hermes_cli import kanban_release
    try:
        ask = json.loads(row.get("human_request") or "null")
    except (TypeError, ValueError):
        return False
    return kanban_release.dead_offer(conn, row["id"], ask)


def _unstamped_offer(conn: sqlite3.Connection, row: dict, filing: Optional[dict]) -> bool:
    """An open ask with no release stamp on a card a release can be offered for now, whose filing record has no
    stamp either: an ask a sweep filed before stamps existed. Its Unblock button can never release the card."""
    from hermes_cli import kanban_release
    from hermes_cli.kanban_open_asks import card_is_open_human_ask
    if filing is None or filing.get(kanban_release.STAMP):
        return False
    try:
        ask = json.loads(row.get("human_request") or "null")
    except (TypeError, ValueError):
        return False
    return (isinstance(ask, dict) and not ask.get(kanban_release.STAMP)
            and card_is_open_human_ask(row["status"], row.get("block_kind"), row.get("human_request"))
            and kanban_release.offer(conn, row["id"]) is not None)


def _repairable(conn: sqlite3.Connection, row: dict, entry: Optional[dict]) -> bool:
    """The ask on ``row`` has a dead Unblock button a re-file can repair: a sweep filed it in this park episode
    (:func:`_filing`), it is not re-filed yet, and either its stamp cannot be honoured now (``dead_offer``) or it
    was filed unstamped (:func:`_unstamped_offer`)."""
    filing = _filing(conn, row["id"], entry)
    return (filing is not None and not _refiled(conn, row["id"], entry)
            and (_dead_offer(conn, row) or _unstamped_offer(conn, row, filing)))


def _filing(conn: sqlite3.Connection, task_id: str, entry: Optional[dict]) -> Optional[dict]:
    """The payload of the filing record a re-file may rely on for the current park episode, else None.

    1. This board's own escalation event with ``request`` after the park entry (``kanban_release.own_events``).
    2. A card rehomed here after its ask: the Board's own ``rehomed`` event (origin ``server``, ``to`` this
       gateway, ``from`` another) attests that ``from`` was the card's home, so an escalation with ``request``
       that ``from`` filed in this episode before the rehome is a sweep's filing too. The new home re-files it
       once (``_refiled``) for the current episode.

    A stamp on the ask column proves nothing (any gateway can write it). An event whose origin a foreign write
    replaced, with no Board rehome naming that origin as the card's earlier home, is not evidence either: no
    local record of the original origin survives, so that shape stays unrepaired."""
    from hermes_cli import kanban_release
    floor = entry["id"] if entry else 0
    for e in kanban_release.own_events(conn, task_id, (EVENT,)):
        if e["id"] > floor and e["payload"].get("request") is True:
            return e["payload"]
    return _rehomed_filing(conn, task_id, floor)


def _rehomed_filing(conn: sqlite3.Connection, task_id: str, floor: int) -> Optional[dict]:
    from hermes_cli.kanban_db_sync import sync_state
    from hermes_cli.kanban_origin import gateway_names
    from hermes_cli.kanban_sync_divergence import _event_order
    if "origin_gateway" not in {r[1] for r in conn.execute("PRAGMA table_info(task_events)")}:
        return None
    own = {gateway_names()[0], str((sync_state(conn) or {}).get("gateway_id") or "")} - {""}
    events = [dict(r) for r in conn.execute(
        "SELECT * FROM task_events WHERE task_id=? AND kind IN (?, 'rehomed') AND id > ?", (task_id, EVENT, floor))]
    homes = []
    for e in events:
        data = _payload(e["payload"])
        if (e["kind"] == "rehomed" and e.get("origin_gateway") == "server" and data.get("to") in own
                and isinstance(data.get("from"), str) and data["from"] and data["from"] not in own):
            homes.append((data["from"], _event_order(e)))
    best = None
    for e in events:
        data = _payload(e["payload"])
        if (e["kind"] == EVENT and data.get("request") is True
                and any(e.get("origin_gateway") == old and _event_order(e) < moved for old, moved in homes)):
            if best is None or _event_order(e) > best[0]:
                best = (_event_order(e), data)
    return best[1] if best else None


def _refiled(conn: sqlite3.Connection, task_id: str, entry: Optional[dict]) -> bool:
    """A re-file is already recorded for this park episode (any origin: it only ever withholds another)."""
    return conn.execute("SELECT 1 FROM task_events WHERE task_id=? AND kind=? AND id > ? LIMIT 1",
                        (task_id, REFILED, entry["id"] if entry else 0)).fetchone() is not None


def _record(filed: dict) -> dict:
    """What a filing event records of the ask it stored: the release offer and the ask's identity
    (``kanban_release._home_filed`` requires both to match before a click releases)."""
    from hermes_cli import kanban_release
    if not filed.get("release_target"):
        return {}
    return {"release_target": filed["release_target"], "ask_sha256": kanban_release.ask_digest(filed)}


def _refile(conn: sqlite3.Connection, row: dict, entry: Optional[dict], *, now: int, age: int) -> bool:
    """Replace an ask whose release button is dead with this sweep's own brief and record the offer.

    Only where a sweep filed the ask in this park episode (``_filing``: this board, or the home a Board rehome
    names) and it is not re-filed yet (``_refiled``): an ask an earlier core filed without recording the offer
    or unstamped, one whose stored text was changed afterwards, or one the card's earlier home filed. The ask is
    rewritten from the brief, so stored text this board never wrote gains nothing, and at most once per park
    episode however often the column is rewritten. The record is a ``stranded_park_refiled`` event, not a second
    escalation: the desk chat was told once."""
    from hermes_cli import kanban_db as kb
    from hermes_cli.kanban_ask_resolved import store_request
    from hermes_cli.kanban_human_request import NONHUMAN_KINDS
    tid = row["id"]
    from hermes_cli.kanban_home_transfer import frozen
    with kb.write_txn(conn):
        if frozen(conn, tid):
            return False
        fresh = conn.execute("SELECT * FROM tasks WHERE id=?", (tid,)).fetchone()
        fresh = dict(fresh) if fresh is not None else None
        from hermes_cli.kanban_release_reserved import reconcile
        if reconcile(conn, tid, for_filing=True):
            return False
        if (fresh is None or fresh["status"] not in PARKED or _leased(fresh, now)
                or not _repairable(conn, fresh, entry)):
            return False
        kind = fresh.get("block_kind")
        if kind in NONHUMAN_KINDS:  # as _escalate: a human ask cannot sit under a dependency/transient/time kind
            kind = "needs_input"
            conn.execute("UPDATE tasks SET block_kind = ? WHERE id = ?", (kind, tid))
        filed = _request(conn, fresh, entry, age, "The earlier ask's release offer was not recorded on this board, "
                         "its text was changed, or the card moved here from the home that filed it", kind)
        store_request(conn, tid, filed)
        kb._append_event(conn, tid, REFILED, {
            "episode_start": entry["created_at"] if entry else int(fresh.get("created_at") or 0),
            "reason": _reason(entry), "request": True, **_record(filed)})
    return True


def _gated(conn: sqlite3.Connection, row: dict) -> dict:
    """``row`` as the escalation gates see it. An ask whose release offer is dead is no open ask: without it the
    card would keep a button that can only be refused and the sweep would never look at it again. It gates like
    any unowned stop (strand age, live owner, once per episode), and an escalation that passes writes the real
    ask over it. Nothing is written otherwise, so a rewritten column cannot make this loop."""
    return {**row, "human_request": None} if _dead_offer(conn, row) else row


def _escalated(conn: sqlite3.Connection, task_id: str, entry: Optional[dict]) -> bool:
    """This board already escalated the card in the current park episode. Only its own events count
    (``kanban_release.own_events``): an escalation event another gateway pushed, or one whose origin a foreign
    write replaced, says nothing about what this board asked, and must not silence the backstop for the episode."""
    from hermes_cli import kanban_release
    floor = entry["id"] if entry else 0
    return any(e["id"] > floor for e in kanban_release.own_events(conn, task_id, (EVENT,)))


# board key -> ``now`` of the last sweep that did work in this process (``sweep_stranded_parks`` throttle).
_LAST_RUN: dict[str, int] = {}


def _board_key(conn: sqlite3.Connection) -> str:
    from hermes_cli.kanban_db_connect import _main_db_file
    return _main_db_file(conn) or f"conn:{id(conn)}"


def _due(conn: sqlite3.Connection, now: int, interval: int) -> bool:
    """At most one working sweep per ``interval`` per board per process: the dispatcher ticks every 60 s and the
    per-card ownership reads (state.db) need not run that often on a loaded hub. Claims the slot when due."""
    key = _board_key(conn)
    last = _LAST_RUN.get(key)
    if last is not None and 0 <= now - last < interval:
        return False
    _LAST_RUN[key] = now
    return True


def sweep_stranded_parks(conn: sqlite3.Connection, *, now: Optional[int] = None,
                         cfg: Optional[dict] = None) -> list[str]:
    """Escalate this gateway's stranded parked cards once per park episode; returns the escalated task ids.
    Throttled to one working pass per ``kanban.stranded_sweep_interval_seconds`` per board (``_due``)."""
    from hermes_cli import kanban_containment_connections as containment
    from hermes_cli.kanban_origin import gateway_names
    from hermes_cli.kanban_wake_check import foreign_ids
    from hermes_cli.kanban_home_transfer import frozen

    park_s, idle_s, desk_ref, interval, defer_s = settings(cfg)
    now = int(now if now is not None else time.time())
    if not _due(conn, now, interval):
        return []
    # A retained copy of another gateway's card has no policy authority here: only the card's home escalates it.
    copies = foreign_ids(conn)
    own = gateway_names()[0]
    desk = _desk(desk_ref, own)
    escalated: list[str] = []
    rows = [dict(r) for r in conn.execute("SELECT * FROM tasks WHERE status IN ('triage','blocked')").fetchall()]
    with Liveness(now=now, idle=idle_s) as liveness:
        for row in rows:
            tid = row["id"]
            if tid in copies or frozen(conn, tid):
                continue
            entry = park_entry(conn, tid)
            from hermes_cli.kanban_release_reserved import reconcile
            try:
                if reconcile(conn, tid):
                    continue
            except (OSError, sqlite3.Error, ValueError, KeyError, TypeError, AttributeError):
                logger.warning("kanban: release application custody unreadable for %s; deferring offer", tid)
                continue
            start = entry["created_at"] if entry else int(row.get("created_at") or 0)
            age = now - start
            if _repairable(conn, row, entry):
                # This board filed the ask in this episode and its release button cannot work: repair it, once.
                try:
                    if _refile(conn, row, entry, now=now, age=age):
                        escalated.append(tid)
                except Exception:  # health: allow BLE001 -- one card's failure must not stop the backstop for the rest
                    logger.warning("kanban: stranded-park re-file failed for %s", tid, exc_info=True)
                continue
            try:
                young = age < park_s
                if young and not _may_offer(conn, tid):
                    continue
                if (_shared_blocker(entry) or _escalated(conn, tid, entry)
                        or _excluded(conn, _gated(conn, row), now, age=age, defer=defer_s)):
                    continue
                human_only = None
                owner = None if young else live_owner(conn, tid, own=own, liveness=liveness)
                if young or owner:
                    # A live chat (or none yet) that cannot release a human-only stop owns nothing it can act on.
                    # Check supervisor custody independently: young parks skip live_owner, and chats win there.
                    if not open_decision_card(conn, tid) and _offer_human_only(
                            conn, tid, entry, own=own, desk=desk, now=now, owned=bool(owner)):
                        escalated.append(tid)
                        continue
                    if young:
                        continue
                    human_only = human_only_stop(conn, tid)  # e.g. a cache-read limit no agent may raise
                    if not human_only:
                        continue
                if _escalate(conn, row, entry, now=now, age=age, defer=defer_s, desk=desk,
                             contained=containment.held(conn, tid), human_only=human_only):
                    escalated.append(tid)
            except Exception:  # health: allow BLE001 -- one card's failure must not stop the backstop for the rest
                logger.warning("kanban: stranded-park escalation failed for %s", tid, exc_info=True)
    return escalated
