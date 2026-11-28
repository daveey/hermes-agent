"""SessionState v2 input collection: every read the pure reducer needs, for one lineage. [daveey]

The collector is the only I/O in a recompute. It reuses the v1 canonical readers
(``hermes_state_session_status_snapshot.collect_parts`` with raw card rows, so clock-derived card state is decided
by the reducer at its own ``now``) and adds what v2 shows beyond v1: each linked card's qualified dependency closure
(``task_links`` parents, bounded), and the current block episode of every blocked/triage card (the lifecycle event
that started it, so a resolution binds to one episode and a later re-block is red again).

A reader that raises is recorded under ``errors`` (unknown coverage), never as an empty reading.
"""
from __future__ import annotations

import json
import sqlite3
import time
from pathlib import Path
from typing import Any, Iterable

MAX_CLOSURE = 200  # dependency-closure cards per lineage
MAX_DEPTH = 8
_ROW_FIELDS = ("id", "title", "status", "assignee", "block_kind", "human_request", "current_run_id", "session_id",
               "awaiting", "created_at", "started_at", "completed_at", "ready_since", "result")
_BLOCKING = frozenset({"blocked", "triage"})


def lineage_of(identity: dict[str, Any], tip: str) -> str:
    """The lineage root from a v1 identity (``owner_epoch = lineage:<root>``); the tip when unknown."""
    epoch = str(identity.get("owner_epoch") or "")
    return epoch[len("lineage:"):] if epoch.startswith("lineage:") and len(epoch) > len("lineage:") else tip


def is_remote(card: dict[str, Any]) -> bool:
    """A replica row (another gateway's card): ``_remote_cards`` rows carry their owner ``gateway``."""
    return bool(card.get("gateway"))


def board_paths() -> dict[str, Path]:
    from hermes_cli.kanban_session_activity import _board_db_paths, _board_slug

    return {_board_slug(path): path for path in _board_db_paths()}


def _json_list(values: Iterable[str]) -> str:
    return json.dumps(sorted(set(values)))


def _parents(conn: sqlite3.Connection, ids: set[str]) -> list[tuple[str, str]]:
    return [(str(r[0]), str(r[1])) for r in conn.execute(
        "SELECT parent_id, child_id FROM task_links WHERE child_id IN (SELECT value FROM json_each(?))",
        (_json_list(ids),))]


def _rows(conn: sqlite3.Connection, ids: set[str]) -> dict[str, dict[str, Any]]:
    from hermes_cli.kanban_table_columns import table_columns

    cols = table_columns(conn, "tasks")
    select = ", ".join(c if c in cols else f"NULL AS {c}" for c in _ROW_FIELDS)
    conn.row_factory = sqlite3.Row
    return {str(r["id"]): dict(r) for r in conn.execute(
        f"SELECT {select} FROM tasks WHERE id IN (SELECT value FROM json_each(?))", (_json_list(ids),))}


def _ask_digests(conn: sqlite3.Connection, ids: set[str]) -> dict[str, str]:
    """``task id -> kanban_release.ask_digest`` of each card's stored ``human_request`` (cards with one only).
    The probe-drop markers ``kanban_ask_resolved.mark_dropped`` writes in place are probe custody, not the ask: a
    dropped resolved_check leaves the same ask, the same episode and its resolution standing."""
    from hermes_cli.kanban_ask_resolved import without_drop_markers
    from hermes_cli.kanban_release import ask_digest
    from hermes_cli.kanban_table_columns import table_columns

    if "human_request" not in table_columns(conn, "tasks"):
        return {}
    out: dict[str, str] = {}
    for tid, raw in conn.execute("SELECT id, human_request FROM tasks WHERE id IN (SELECT value FROM json_each(?)) "
                                 "AND human_request IS NOT NULL AND human_request != ''", (_json_list(ids),)):
        try:
            ask = json.loads(raw)
        except (TypeError, ValueError):
            ask = raw  # unparseable text is still an identity: a changed string is a different ask
        if isinstance(ask, dict):
            ask = without_drop_markers(ask)
        if ask is not None:
            out[str(tid)] = ask_digest(ask)[:16]
    return out


def block_episodes(conn: sqlite3.Connection, ids: set[str]) -> dict[str, str]:
    """``task id -> 'evt:<id>'`` of the lifecycle event that began each card's current blocked/triage episode,
    suffixed ``/ask:<digest>`` with the identity of the card's stored ask when it has one. The ask is part of the
    episode: a new or changed ask filed while the card stays blocked/triage (no new lifecycle event) is a new
    episode, so a click on the earlier state is stale and a resolution of the earlier ask does not cover it."""
    start = _block_starts(conn, ids)
    digests = _ask_digests(conn, set(start))
    return {tid: f"{evt}/ask:{digests[tid]}" if tid in digests else evt for tid, evt in start.items()}


def _block_starts(conn: sqlite3.Connection, ids: set[str]) -> dict[str, str]:
    from hermes_cli.kanban_triage_attention import LIFECYCLE_KINDS, _obj, landing

    if not ids:
        return {}
    phase: dict[str, Any] = {}
    start: dict[str, str] = {}
    for row in conn.execute(
            "SELECT id, task_id, kind, payload FROM task_events WHERE task_id IN (SELECT value FROM json_each(?)) "
            "AND kind IN (SELECT value FROM json_each(?)) ORDER BY id",
            (_json_list(ids), json.dumps(list(LIFECYCLE_KINDS)))):
        tid = str(row[1])
        landed = landing(row[2], _obj(row[3]))
        if landed is None:
            continue
        if landed in _BLOCKING and phase.get(tid) not in _BLOCKING:
            start[tid] = f"evt:{row[0]}"
        elif landed not in _BLOCKING:
            start.pop(tid, None)
        phase[tid] = landed
    return start


def gateway_aliases(home: Path) -> list[str]:
    """Read only the installation owning this database, never mint an identity."""
    from hermes_constants import get_default_hermes_root
    from hermes_cli.install_identity import _read_existing

    install, _ = _read_existing(get_default_hermes_root(home=home) / 'install_id')
    return [f'install:{install}'] if install else []


def collect(db: Any, tip: str, *, trigger: str = "manual", concluding: frozenset[str] = frozenset()) -> dict[str, Any]:
    """Every input :func:`hermes_session_state_reducer.reduce` needs for the lineage whose live tip is ``tip``."""
    import hermes_state_outcome as so
    from hermes_state_session_status_snapshot import collect_parts

    acquired_at = time.time()
    row = so._row(db, tip) or {}
    stored = so._parse(row.get("outcome_json")) or None
    parts = collect_parts(db, tip, stored, trigger=trigger, concluding=concluding, card_rows=True)
    errors: dict[str, str] = {}
    # V1's obligation list intentionally excludes terminal rows. V2 also owns
    # confirmed history, so read it separately without widening v1 classification.
    from hermes_cli.kanban_session_activity import session_outcome_tasks

    try:
        history = session_outcome_tasks(parts['ids'], ('done', 'archived'), stale_ok=True)
    except (OSError, sqlite3.Error, ValueError) as exc:
        history = []
        errors['card_history'] = type(exc).__name__
    paths = board_paths()
    from hermes_session_state_graph import collect_graph

    dependency_graph = collect_graph([*parts.get("card_rows", ()), *history], paths,
                                     str(parts["identity"].get("gateway") or "local"))
    errors.update(dependency_graph["errors"])
    from hermes_session_state_requests import collect_requests

    requests, request_errors = collect_requests(Path(db.db_path).parent, tip, parts['ids'], parts['identity'])
    errors.update(request_errors)
    from hermes_session_state_runtime import collect_runtime

    runtime, runtime_errors = collect_runtime(db, parts)
    errors.update(runtime_errors)
    stored_status = (stored or {}).get("status") if isinstance(stored, dict) else None
    return {"tip": tip, "lineage": lineage_of(parts["identity"], tip), "parts": parts, "acquired_at": acquired_at,
            "errors": errors, "stored_status": stored_status if isinstance(stored_status, dict) else None,
            "gateway_aliases": gateway_aliases(Path(db.db_path).parent),
            "trigger": trigger, "dependency_graph": dependency_graph, "requests": requests, "runtime": runtime}
