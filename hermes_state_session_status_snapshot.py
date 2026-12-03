"""Canonical session-status snapshot over the existing outcome readers, and its fenced publication. [daveey]

``refresh_outcome`` stores one envelope under ``outcome_json["status"]`` (``hermes_state_session_status``):
qualified identity, request generation, per-source coverage, a monotonic revision and
``presentation.stripe``. It is computed from work evidence only: no summary judge, no prose heuristic
and no declaration can select it; those stay explanation on the surrounding outcome.

Every required source is read strictly here. A reader that raises is *unknown coverage* for this
snapshot (never an empty list), which the reducer turns into a non-green ``source_unknown`` revision;
the next successful refresh recovers. Publication compares the stored value and the newest user row
it was collected against, so a stale collector retries instead of overwriting its successor.

Known limits (stated, not hidden): a revision certifies one pass over these readers, not cross-source
atomicity; a process no longer inside the registry's retention window is not counted (not a claim it
succeeded); a turn that was never observed with ownership tokens keeps the transcript reading.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import logging
import time
from copy import deepcopy
from pathlib import Path
from typing import Any, Callable, Optional

from hermes_state_session_status import _OPEN, STATUS_VERSION, reduce_status

logger = logging.getLogger(__name__)

CAS_ATTEMPTS = 3
_GENERATION_SCAN_ROWS = 200
_SINGULAR = {"cards": "card", "controls": "control", "subagents": "subagent", "processes": "process",
             "goals": "goal"}


def _so():
    import hermes_state_outcome

    return hermes_state_outcome


def _digest(items: Any) -> str:
    text = json.dumps(items, sort_keys=True, default=str, separators=(",", ":"))
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:16]


def _identity(db: Any, tip: str, ids: list[str]) -> dict[str, str]:
    home = Path(db.db_path).parent
    gateway = ""
    with contextlib.suppress(ImportError, OSError, ValueError):
        from hermes_cli.kanban_origin import gateway_names

        gateway = gateway_names()[0] or ""
    marks = ",".join("?" * len(ids))
    root = db._read_one(f"SELECT id FROM sessions WHERE id IN ({marks}) ORDER BY started_at ASC, id ASC LIMIT 1",
                        tuple(ids))
    return {"gateway": gateway or "local",
            "profile": home.name if home.parent.name == "profiles" else "default",
            "session_id": tip, "owner_epoch": f"lineage:{root['id'] if root is not None else tip}"}


def _generation(db: Any, tip: str) -> tuple[int, float]:
    """(id, timestamp) of the newest genuine user request. A provenance-validated informational notice or
    completion note is not a request; any other user row (typed, steered, folded or unproven) is."""
    so = _so()
    rows = db._read_all(
        "SELECT id, role, content, display_kind, display_metadata, timestamp FROM messages"
        " WHERE session_id = ? AND active = 1 AND role = 'user' ORDER BY id DESC LIMIT ?",
        (tip, _GENERATION_SCAN_ROWS))
    for row in map(dict, rows):
        if so._completion_note(row) is None:
            return int(row["id"]), float(row.get("timestamp") or 0)
    return 0, 0.0


def _user_fence(db: Any, tip: str) -> int:
    row = db._read_one("SELECT COALESCE(MAX(id), 0) AS top FROM messages WHERE session_id = ? AND role = 'user'",
                       (tip,))
    return int(row["top"]) if row is not None else 0


def _live_tokens(db: Any, tip: str) -> set[str]:
    """``_live_turn_tokens`` without its swallowed fallbacks: an unreadable lease or routing store raises."""
    from tui_gateway.turn_marker import UPDATE_HOLD_QUEUE_REASON, marker_writer_state, read_turn_marker

    so = _so()
    tokens = set()
    marker = read_turn_marker(Path(db.db_path).parent, tip)
    if marker and marker.get("reason") != UPDATE_HOLD_QUEUE_REASON and marker_writer_state(marker) == "alive":
        tokens.add(so.marker_identity(marker))
    owner = so._durable_turn_owner(db, tip)
    if owner is not None:
        tokens.add(f"lease:{owner['holder']}")
    tokens.update(so._gateway_turn_tokens(db, tip))
    return tokens


def _transcript_turn(tail: list[dict]) -> dict[str, str]:
    """Main's transcript reading of the owning turn, minus the summary judge and prose heuristic."""
    so = _so()
    if not tail:
        return {"state": "never_started"}
    lost = so._lost_request(tail)
    if lost:
        return {"state": "failed" if lost == "turn_failed" else "interrupted", "reason": lost}
    reason = so._tail_reason(tail)
    if reason:
        return {"state": "failed" if reason == "turn_failed" else "interrupted", "reason": reason}
    return {"state": "completed"}


def _turn(tail: list[dict], live: set[str], concluding: frozenset[str], trigger: str, evidence: dict,
          generation: int) -> tuple[dict, dict]:
    """The owning turn for this generation, and the token evidence to keep.

    A turn observed with ownership tokens settles only on a ``turn_end`` naming one of them; the newest
    admission decides (a new genuine request, or a live turn sharing no token, replaces the older one). A
    generation never observed with tokens keeps the transcript reading unchanged."""
    same = evidence.get("generation") == generation
    admitted = set(evidence.get("admitted") or ()) if same else set()
    settled = set(evidence.get("settled") or ()) if same else set()
    if live:
        admitted, settled = (admitted | live, settled) if admitted & live else (set(live), set())
        turn = {"state": "running"}
    else:
        if trigger == "turn_end" and concluding and (not admitted or admitted & concluding):
            admitted |= concluding
            settled |= concluding
        turn = ({"state": "unsettled", "reason": "turn_unsettled"} if admitted and not settled & admitted
                else _transcript_turn(tail))
    kept = {"generation": generation, "admitted": sorted(admitted), "settled": sorted(settled)} if admitted else {}
    return {**turn, "generation": generation}, kept


def _open_state(state: Any) -> str:
    return state if state in _OPEN or state == "retained" else "waiting"


def _control_items(sid: str) -> tuple[list[dict], list[dict]]:
    """Registered providers, strictly: a raising provider is unknown controls, never 'no open ask'."""
    so = _so()
    decisions, waits = [], []
    for _name, fn in list(so._providers.items()):
        result = fn(sid)
        if result is None:  # providers may explicitly have no contribution for this session
            continue
        if not isinstance(result, dict):
            raise ValueError("malformed control result")
        for key, normalizer, target in (("decision_items", so._decision_item, decisions), ("waiting_on", so._wait_item, waits)):
            # Omitted collections mean no contribution; supplied null/non-lists are unavailable evidence.
            values = result.get(key, [])
            if not isinstance(values, list):
                raise ValueError("malformed control items")
            for value in values:
                item = normalizer(value)
                if item is None:
                    raise ValueError("malformed control item")
                target.append(item)
    return decisions, waits


def _process_items(db: Any, tip: str) -> list[dict]:
    """Live and retained processes of this chat from the registry's strict qualified inventory."""
    foreign, own = _process_inventory(db, tip)
    return foreign + own


def _process_inventory(db: Any, tip: str, *, proof: bool = False) -> tuple[list[dict], list[dict]]:
    """``(checkpoint-only items another backend supervises, this interpreter's own registry rows)``.
    ``proof`` adds a running host process's ``pid`` and ``birth`` (kernel start time)."""
    from tools.process_registry import process_registry
    from hermes_state_process_checkpoint import checkpoint_items
    from tools.process_registry_results import _owner_pass

    # One lineage handle for the whole inventory (results, owner filter, checkpoint), opened under the owner's home.
    with _so()._owner_scope(db), _owner_pass():
        rows = process_registry.list_sessions(include_retained=True, strict=True, owner_session_id=tip)
        checkpoints = checkpoint_items(process_registry, tip, {row['session_id'] for row in rows}, proof=proof)
    items = []
    for row in rows:
        if row.get("status") != "exited":
            state = "running"
        else:
            state = "succeeded" if row.get("exit_code") == 0 else "failed"
        item = {"kind": "process", "id": f"process:{row['session_id']}", "state": state,
                "at": float(row.get("exited_at") or 0)}
        if state == "failed" and (row.get("acknowledged") or process_registry.is_completion_consumed(row["session_id"])):
            item["acknowledged"] = True  # the agent read this exit (poll acknowledge / wait / log): handled
        if proof and state == "running":
            item.update(_host_proof(process_registry.get(row["session_id"])))
        items.append(item)
    return list(checkpoints), items


def _process_source(db: Any) -> str:
    """Which inventory a process reading is: this host plus the checkpoint file it read (one per Hermes home,
    resolved under the chat owner's home like the reading itself). The path is canonical (symlinks resolved):
    two spellings of one home are one inventory, or a reading through one spelling could never settle what
    was reported through the other."""
    import os
    import socket
    from tools.process_registry import _checkpoint_path

    with _so()._owner_scope(db):
        path = os.path.realpath(_checkpoint_path())
    host = "-".join(socket.gethostname().split())[:120] or "unknown-host"
    return f"{host}:{hashlib.sha256(path.encode('utf-8', 'surrogatepass')).hexdigest()[:16]}"


def _host_proof(session: Any) -> dict[str, int]:
    """``pid`` + ``birth`` of a host process: what lets any interpreter of this source later prove it dead."""
    pid, birth = getattr(session, "pid", None), getattr(session, "host_start_time", None)
    if getattr(session, "pid_scope", None) != "host" or type(pid) is not int or type(birth) is not int:
        return {}
    return {"pid": pid, "birth": birth} if pid > 0 and birth > 0 else {}


def process_evidence(db: Any, sid: str) -> dict[str, Any]:
    """What this interpreter knows of the chat's processes, for the Aurora control plane's refresh, which
    cannot see the registry or checkpoint of the gateway owning the chat (without it a chat whose background
    processes still ran read as ``done``).

    ``{"processes": [...]}`` is evidence, never an inventory: one home has several interpreters (gateway,
    per-turn workers, CLI), each holding part of its processes in memory, and their checkpoint is best-effort,
    so no reader can prove its list complete. The control plane therefore changes only the processes a
    reading names, under ``process_source`` (this host + home); nothing is settled by omission (see
    ``gone_processes``). A raising reader is ``{"processes_error": ...}``; a source that cannot be named
    sends no reading at all."""
    with _so()._db_scope(db) as handle:
        try:
            source = _process_source(handle)
        except Exception:  # health: allow BLE001 -- an unnamed source asserts nothing; prior evidence is kept
            logger.warning("session status: process source unavailable for %s (aurora refresh)", sid, exc_info=True)
            return {}
        try:
            foreign, own = _process_inventory(handle, _so()._tip(handle, sid), proof=True)
        except Exception as exc:  # health: allow BLE001 -- any reader failure is unknown coverage, never empty
            logger.warning("session status: processes unreadable for %s (aurora refresh)", sid, exc_info=True)
            return {"process_source": source, "processes_error": f"process_read_failed:{type(exc).__name__}"}
    keep = ("id", "state", "at", "acknowledged", "label", "pid", "birth")
    return {"process_source": source, "processes": [{k: item[k] for k in keep if k in item} for item in foreign + own]}


def gone_processes(reading: dict[str, Any], response: Any) -> list[dict[str, str]]:
    """Processes the control plane still waits on for this source that this reading did not name and that
    are provably dead (their recorded pid no longer runs with that birth): an exit nobody observed, e.g. one
    during a gateway restart. A pid that still runs, or whose start time cannot be read, proves nothing."""
    from tools.process_registry import process_registry

    if "processes" not in reading or not isinstance(response, dict):
        return []
    named = {item["id"] for item in reading["processes"]}
    gone = []
    for item in response.get("process_source_open") or ():
        if not isinstance(item, dict) or not isinstance(item.get("id"), str) or item["id"] in named:
            continue
        pid, birth = item.get("pid"), item.get("birth")
        if type(pid) is not int or type(birth) is not int or pid <= 0 or birth <= 0:
            continue
        if process_registry._detached_host_fate(pid, birth) != "running":
            gone.append({"id": item["id"], "state": "gone"})
    return gone


def aurora_refresh(db: Any, sid: str, trigger: str, post: Any) -> Any:
    """One Aurora outcome refresh carrying this interpreter's process evidence; when the control plane answers
    with open processes of this source that are provably dead, a second request names them ``gone``."""
    reading = process_evidence(db, sid)
    res = post(sid, trigger=trigger, process_evidence=reading)
    try:
        gone = gone_processes(reading, res)
    except Exception:  # health: allow BLE001 -- an unproven exit stays waited on; the refresh itself stands
        logger.warning("session status: could not check reported processes of %s", sid, exc_info=True)
        return res
    if not gone:
        return res
    return post(sid, trigger=trigger, process_evidence={"process_source": reading["process_source"], "processes": gone}) or res


def _goal_items(db: Any, ids: list[str]) -> list[dict]:
    """The exact owned ``goal:<sid>`` records; a malformed record raises (unknown), it is not 'no goal'."""
    items = []
    for sid in ids:
        row = db._read_one("SELECT value FROM state_meta WHERE key = ?", (f"goal:{sid}",))
        if row is None or row["value"] in (None, ""):
            continue
        data = json.loads(row["value"])
        if not isinstance(data, dict) or data.get("status") not in ("active", "paused", "done", "cleared"):
            raise ValueError("malformed goal record")
        if data["status"] in ("active", "paused"):
            if not isinstance(data.get("goal"), str) or not data["goal"].strip():
                raise ValueError("malformed open goal")
            items.append({"kind": "goal", "id": f"goal:{sid}", "state": "running" if data["status"] == "active" else "waiting"})
    return items


def _subagent_items(db: Any, ids: list[str], since: float) -> tuple[list[dict], list[dict]]:
    """(running + lost during this generation, lost before it)."""
    so = _so()
    every = so._lost_subagent_items(db, ids, None)
    current = {item["id"] for item in (so._lost_subagent_items(db, ids, since) if since else every)}

    def tagged(items: list[dict]) -> list[dict]:
        return [{"id": f"subagent:{item['id']}", "state": item["state"]} for item in items]

    # Closed child rows are still evidence: reaping/loss must not erase a child seen running.
    from hermes_state_common import _placeholders, _sql_json_extract
    ended = db._read_all(
        "SELECT id, ended_at, end_reason FROM sessions WHERE parent_session_id IN (" + _placeholders(ids) + ")"
        " AND ended_at IS NOT NULL AND end_reason != 'compression' AND ended_at >= ?"
        " AND (source = 'subagent' OR " + _sql_json_extract('model_config', '$._delegate_from') + " IS NOT NULL)",
        (*ids, time.time() - so.SUBAGENT_LOST_BOUND_S))
    for row in ended:
        tail = so._without_finished_notes(so._tail(db, row["id"]))
        turn = _transcript_turn(tail)["state"]
        if row["end_reason"] in ("agent_close", "completed") and turn == "completed":
            continue
        item = {"id": str(row["id"]), "state": "failed" if turn == "failed" else "lost"}
        every.append(item)
        if not since or float(row["ended_at"]) >= since:
            current.add(item["id"])
    return (tagged(so._subagent_items(db, ids)) + tagged([i for i in every if i["id"] in current]),
            tagged([i for i in every if i["id"] not in current]))


def collect_parts(db: Any, tip: str, stored: Optional[dict], *, trigger: str,
                  concluding: frozenset[str] = frozenset(), card_rows: bool = False) -> dict[str, Any]:
    """I/O half of :func:`canonical_status`: every qualified reading for ``tip`` (a raising reader is an
    ``errors`` entry, never empty evidence). ``card_rows`` keeps the raw listed card rows instead of their
    reduced items, so a pure caller (SessionState v2) decides clock-derived card state at its own ``now``."""
    from hermes_cli.kanban_counts_agreement import CountsPending

    so = _so()
    prior = stored.get("status") if isinstance(stored, dict) else None
    prior = prior if isinstance(prior, dict) and prior.get("status_version") == STATUS_VERSION else None
    errors: dict[str, str] = {}

    def read(name: str, fn: Callable[[], Any], empty: Any) -> Any:
        try:
            return fn()
        except Exception as exc:  # health: allow BLE001 -- any reader failure is unknown coverage, never empty
            if name == "cards" and isinstance(exc, CountsPending):
                # Bounded agreement deliberately defers; retain unknown coverage below.
                logger.info("session status: cards pending count agreement for %s", tip)
            else:
                logger.warning("session status: %s unreadable for %s", name, tip, exc_info=True)
            errors[name] = f"{_SINGULAR.get(name, name)}_read_failed:{type(exc).__name__}"
            return empty

    ids = read("turn", lambda: so._lineage_ids(db, tip), [tip])
    fallback_identity = (prior or {}).get("identity") or {
        "gateway": "local", "profile": "default", "session_id": tip, "owner_epoch": "unknown"}
    identity = read("turn", lambda: _identity(db, tip, ids), fallback_identity)
    same_owner = prior is not None and prior.get("identity") == identity
    generation, since = read("turn", lambda: _generation(db, tip), (int((prior or {}).get("generation") or 0), 0.0))
    if same_owner:  # a rewound transcript never regresses the generation it already published
        generation = max(generation, int(prior.get("generation") or 0))
    row = so._row(db, tip) or {}
    tail = read("turn", lambda: so._without_finished_notes(so._tail(db, tip)), [])
    live = read("turn", lambda: _live_tokens(db, tip) - concluding, set())
    kept = (prior.get("turn_evidence") or {}) if same_owner else {}
    turn, evidence = _turn(tail, live, concluding, trigger, kept, generation)
    parts: dict[str, Any] = {"prior": prior, "ids": ids, "identity": identity, "generation": generation,
                             "since": since, "started": bool(tail), "turn": turn, "evidence": evidence,
                             "live": sorted(live), "muted": bool(row.get("muted")), "errors": errors}
    if card_rows:
        parts["card_rows"] = read("cards", lambda: so._read_card_rows(ids), [])
    else:
        parts["card_items"] = read("cards", lambda: so._card_items(ids), ([], []))
    parts["control_asks"], parts["control_waits"] = read("controls", lambda: _control_items(tip), ([], []))
    subagents, lost_before = read("subagents", lambda: _subagent_items(db, ids, since), ([], []))
    from hermes_state_subagent_resolution import resolved_subagents

    resolved = read("subagents", lambda: resolved_subagents(db, ids, (prior or {}).get("failures") or []), set())
    parts["subagents"] = [s for s in subagents if s["state"] == "running" or s["id"] not in resolved]
    parts["lost_before"] = [s for s in lost_before if s["id"] not in resolved]
    processes = read("processes", lambda: _process_items(db, tip), [])
    acknowledged = resolved | {p["id"] for p in processes if p.get("acknowledged")}
    parts["processes"] = [p for p in processes if p["id"] not in acknowledged]
    parts["acknowledged"] = acknowledged
    parts["goals"] = read("goals", lambda: _goal_items(db, ids), [])
    return parts


def assemble(parts: dict[str, Any], *, now: float) -> tuple[dict[str, Any], dict[str, Any]]:
    """Pure half of :func:`canonical_status`: ``(snapshot, reducer base)`` for ``reduce_status`` from
    :func:`collect_parts`' readings at clock ``now``. Never mutates ``parts``."""
    errors = dict(parts["errors"])
    identity, generation, since, prior = parts["identity"], parts["generation"], parts["since"], parts["prior"]
    if "card_rows" in parts:
        card_asks, card_waits = _so().card_items_from_rows(parts["card_rows"], now=now)
    else:
        card_asks, card_waits = parts["card_items"]
    if any(w.get("state") == "source_unknown" for w in card_waits):
        errors["cards"] = "card_status_unavailable"
    control_asks, control_waits = parts["control_asks"], parts["control_waits"]
    subagents, lost_before, processes = parts["subagents"], parts["lost_before"], parts["processes"]
    goals, turn = parts["goals"], parts["turn"]
    # Work that failed before this generation's request is retained failure, cleared only by this
    # generation's own successful completion; it is not this generation's linked work.
    earlier = [p for p in processes if p["state"] == "failed" and 0 < p["at"] < since]
    work = ([{"kind": "card", "id": f"card:{w['id']}", "state": _open_state(w.get("state")),
              **({"retained_stop": w["retained_stop"], "label": w.get("label")} if w.get("retained_stop") else {}),
              **({"triage_overdue": True} if w.get("triage_overdue") is True else {})} for w in card_waits]
            # The provider's own label is what names the wait to a person; the reducer passes it through to ``on``.
            + [{"kind": w["kind"], "id": f"control:{w['id']}", "state": _open_state(w.get("state")),
                **({"label": w["label"]} if w.get("label") else {})} for w in control_waits]
            + [{"kind": "subagent", "id": s["id"], "state": s["state"]} for s in subagents]
            + [{"kind": "process", "id": p["id"], "state": p["state"]} for p in processes if p not in earlier]
            + deepcopy(goals))
    asks = control_asks + card_asks
    readings = {"cards": [card_asks, card_waits], "controls": [control_asks, control_waits],
                "turn": [turn, parts["live"]], "subagents": [subagents, lost_before],
                "processes": processes, "goals": goals}
    sources = {}
    for name, items in readings.items():
        revision = _digest(items)
        sources[name] = {"identity": identity, "generation": generation, "revision": revision,
                         "current_revision": revision,
                         **({"coverage": "unknown", "reason": errors[name]} if name in errors
                            else {"coverage": "complete"})}
    base = deepcopy(prior) if prior is not None else {"status_version": STATUS_VERSION}
    # An acknowledged failed exit is handled work: it leaves the retained failures too.
    base["failures"] = [f for f in base.get("failures") or () if f.get("id") not in parts["acknowledged"]]
    known = {failure.get("id") for failure in base.get("failures") or ()}
    base["failures"] = list(base.get("failures") or ()) + [
        {"id": item["id"], "generation": max(0, generation - 1), "state": item["state"]}
        for item in [*earlier, *lost_before] if item["id"] not in known]
    snapshot = {"identity": identity, "generation": generation, "started": parts["started"], "turn": deepcopy(turn),
                "sources": sources, "work": deepcopy(work), "asks": deepcopy(asks), "muted": parts["muted"]}
    return snapshot, base


def finish_status(status: dict[str, Any], parts: dict[str, Any]) -> dict[str, Any]:
    """The revision is counted against what was actually published, not the failure-seeded reducer base."""
    prior = parts["prior"]
    semantic = {key: value for key, value in status.items() if key != "revision"}
    unchanged = prior is not None and all(prior.get(key) == value for key, value in semantic.items())
    status["revision"] = int((prior or {}).get("revision") or 0) + (0 if unchanged else 1)
    if parts["evidence"]:
        status["turn_evidence"] = parts["evidence"]
    return status


def canonical_status(db: Any, tip: str, stored: Optional[dict], *, trigger: str,
                     concluding: frozenset[str] = frozenset()) -> dict[str, Any]:
    """Collect one qualified snapshot for ``tip`` and reduce it against the stored envelope."""
    parts = collect_parts(db, tip, stored, trigger=trigger, concluding=concluding)
    snapshot, base = assemble(parts, now=time.time())
    return finish_status(reduce_status(snapshot, previous=base), parts)



def _publish(db: Any, tip: str, raw: Any, fence: int, outcome: dict) -> bool:
    """Write only if the stored outcome and the newest user row are still the ones collected against."""
    payload = json.dumps(outcome, ensure_ascii=False, separators=(",", ":"))
    return db._write_rowcount(
        "UPDATE sessions SET outcome_json = ?, outcome_at = ? WHERE id = ? AND outcome_json IS ?"
        " AND (SELECT COALESCE(MAX(id), 0) FROM messages WHERE session_id = ? AND role = 'user') = ?",
        (payload, time.time(), tip, raw, tip, fence)) > 0


def refresh(db: Any, sid: str, trigger: str, concluding: frozenset[str]) -> dict[str, Any]:
    """``refresh_outcome``'s body: derive the explanation, reduce the canonical status, publish fenced."""
    so = _so()
    tip = so._tip(db, sid)
    for _attempt in range(CAS_ATTEMPTS):
        tip = so._tip(db, sid)
        row = so._row(db, tip)
        shared = so._card_read.set({})  # the explanation and the status reduce one card read
        try:
            try:
                derived = so._derive(db, tip, concluding=concluding)
            except Exception:  # health: allow BLE001 -- explanation failure must not retain a stored green status
                logger.warning("session outcome explanation unreadable for %s", tip, exc_info=True)
                derived = {"kind": "unresolved", "reason": "source_unknown", "source": "derived", "at": time.time()}
            if row is None:
                return derived
            raw, fence = row.get("outcome_json"), _user_fence(db, tip)
            stored = so._parse(raw)
            derived = {**derived,
                       "status": canonical_status(db, tip, stored, trigger=trigger, concluding=concluding)}
        finally:
            so._card_read.reset(shared)
        if so._same(stored, derived):
            # Unchanged is only an answer while it is still what is stored for the same newest request.
            if (so._row(db, tip) or {}).get("outcome_json") == raw and _user_fence(db, tip) == fence:
                return stored
            continue
        if _publish(db, tip, raw, fence, derived):
            logger.debug("session outcome %s -> %s/%s (%s)", tip, derived.get("kind"),
                         derived["status"].get("kind"), trigger)
            return derived
    # Every attempt met a successor's write or a newer request: theirs stands, and their own refresh follows.
    logger.warning("session outcome refresh (%s) for %s lost %d publication races; successor kept",
                   trigger, tip, CAS_ATTEMPTS)
    return so._parse((so._row(db, tip) or {}).get("outcome_json")) or derived
