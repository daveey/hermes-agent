"""Aurora Kanban sidebar session-row annotation helpers.

Topical sibling of ``hermes_cli.aurora_kanban`` — re-exported from ``aurora_kanban``
and ``aurora_kanban_panel`` for full backward compatibility.
"""
from __future__ import annotations

import json
import logging
import os
from pathlib import Path
import socket
import time
from typing import TYPE_CHECKING, Any, Mapping

from hermes_cli.aurora_read_cache import poller_read_scope

if TYPE_CHECKING:
    from hermes_cli.aurora_kanban import AuroraKanbanClient

_log = logging.getLogger(__name__)

_CARD_ONLY_STUCK_REASONS: frozenset[str] = frozenset({
    "needs_you",
    "triage_overdue",
    "linked_work_open",
    "linked_work_running",
    "linked_work_retained",
    "linked_work_unsuccessful",
    "external_down",
})

_NON_RETAINED_CARD_STUCK_REASONS: frozenset[str] = frozenset({
    "needs_you",
    "triage_overdue",
    "linked_work_open",
    "linked_work_running",
    "external_down",
})


def _ak():
    from hermes_cli import aurora_kanban

    return aurora_kanban


def _panel():
    from hermes_cli import aurora_kanban_panel

    return aurora_kanban_panel


def _resolve_gateway_profile() -> tuple[str, str]:
    """Resolve the local canonical ``(gateway, profile)`` scope without opening any SQLite DB."""
    gw_env = os.environ.get("HERMES_GATEWAY_NAME")  # health: allow HX002 -- gateway host identity override for Aurora scope
    gw: str | None = (gw_env or "").strip() or None
    prof: str | None = (os.environ.get("HERMES_PROFILE") or "").strip() or None
    if not gw:
        try:
            from hermes_cli import kanban_db_sync as _kds

            cand = _kds.sync_config().get("gateway")
            if isinstance(cand, str) and cand.strip():
                gw = cand.strip()
        except (ImportError, OSError, ValueError, TypeError, KeyError, AttributeError):
            _log.debug("aurora_kanban: kanban_db_sync gateway lookup unavailable", exc_info=True)
    if not gw:
        try:
            mail_cfg = Path(os.environ.get("HERMES_MAIL_CONFIG") or Path.home() / ".config" / "hermes-mail" / "config.json")  # health: allow HX002 -- explicit hermes-mail config path override from main
            if mail_cfg.is_file():
                cand = json.loads(mail_cfg.read_text(encoding="utf-8-sig")).get("gateway")
                if isinstance(cand, str) and cand.strip():
                    gw = cand.strip()
        except (OSError, ValueError, TypeError, AttributeError):
            _log.debug("aurora_kanban: hermes-mail gateway lookup unavailable", exc_info=True)
    if not prof:
        try:
            from hermes_cli.profiles import current_profile_name

            prof = current_profile_name("default") or "default"
        except (ImportError, OSError, ValueError, TypeError, RuntimeError):
            _log.debug("aurora_kanban: current_profile_name lookup failed", exc_info=True)
            prof = "default"
    if not gw:
        host = (socket.gethostname() or "hub").strip()
        gw = "hub" if host == "hermes-hub" else host
    return str(gw), str(prof or "default")


def _is_explicit_card_ask_item(item: Any) -> bool:
    if not isinstance(item, Mapping):
        return False
    if item.get("card_id"):
        return True
    if str(item.get("id") or "").startswith("card:"):
        return True
    return item.get("kind") == "card"


def _is_card_ask_item(item: Any) -> bool:
    """True for a Kanban card ask or its paired user-steps mirror (choices with ``card-*`` values)."""
    if _is_explicit_card_ask_item(item):
        return True
    if not isinstance(item, Mapping):
        return False
    choices = item.get("choices")
    if isinstance(choices, list) and choices:
        if all(
            isinstance(ch, Mapping)
            and str(ch.get("value") or ch.get("id") or "").startswith("card-")
            for ch in choices
        ):
            return True
    return False


def _make_outcome_status(
    existing_st: Mapping[str, Any],
    row: Mapping[str, Any],
    *,
    kind: str,
    stripe: str,
    reason_codes: list[str],
    gw: str,
    prof: str,
    items: list[Any] | None = None,
) -> dict[str, Any]:
    existing_id = existing_st.get("identity") if isinstance(existing_st.get("identity"), dict) else {}
    rev = existing_st.get("revision")
    gen = existing_st.get("generation")
    lineage_root = str(row.get("_lineage_root_id") or row.get("id") or "aurora")
    out: dict[str, Any] = {
        **existing_st,
        "status_version": 1,
        "kind": kind,
        "revision": rev if isinstance(rev, int) and not isinstance(rev, bool) and rev >= 0 else 1,
        "generation": gen if isinstance(gen, int) and not isinstance(gen, bool) and gen >= 0 else 1,
        "identity": {
            "gateway": str(existing_id.get("gateway") or gw),
            "profile": str(existing_id.get("profile") or row.get("profile") or prof),
            "session_id": str(existing_id.get("session_id") or row.get("id") or ""),
            "owner_epoch": str(existing_id.get("owner_epoch") or f"lineage:{lineage_root}"),
        },
        "coverage": {"state": "complete", "reasons": []},
        "presentation": {"stripe": stripe, "reason_codes": reason_codes},
    }
    if items is not None:
        out["items"] = items
    return out


def _evaluate_stuck_outcome_action(
    outcome: dict[str, Any],
    existing_st: dict[str, Any],
    *,
    existing_kind: Any,
    existing_reasons: list[str],
    owned: list[dict[str, Any]],
    ext_down: int,
) -> tuple[str, list[Any]]:
    """Return ``('clear', [])``, ``('trim', remaining_items)``, or ``('keep', [])``."""
    existing_items = (
        list(existing_st.get("items") or ())
        if isinstance(existing_st.get("items"), list)
        else (list(outcome.get("items") or ()) if isinstance(outcome.get("items"), list) else [])
    )
    is_decision = existing_kind == "decision" or "needs_you" in existing_reasons or "human_ask" in existing_reasons
    if is_decision:
        if existing_items:
            remaining = [it for it in existing_items if not _is_card_ask_item(it)]
            has_explicit_card = any(_is_explicit_card_ask_item(it) for it in existing_items)
            if not remaining and (has_explicit_card or set(existing_reasons) <= {"needs_you"}):
                return "clear", []
            if len(remaining) < len(existing_items):
                return "trim", remaining
            return "keep", []
        return ("clear", []) if set(existing_reasons) == {"needs_you"} else ("keep", [])

    if existing_reasons and set(existing_reasons) <= _CARD_ONLY_STUCK_REASONS:
        if "triage_overdue" in existing_reasons and any(c.get("status") == "triage" for c in owned):
            return "keep", []
        if "external_down" in existing_reasons and ext_down > 0:
            return "keep", []
        if not owned or set(existing_reasons) <= _NON_RETAINED_CARD_STUCK_REASONS:
            return "clear", []
    return "keep", []


def _reconcile_stale_card_stuck_outcome(
    row: dict[str, Any],
    *,
    owned: list[dict[str, Any]],
    running_cards: list[dict[str, Any]],
    ext_down: int,
    gw: str,
    prof: str,
) -> None:
    """Clear a stale card-driven ``stuck``/``decision`` outcome when Aurora Kanban has zero blocked cards.

    Preserves ``muted``, active own-turn ``running``, ``coverage.state == 'unknown'``, non-card
    ``unresolved`` failures, genuine open chat-level asks, and live ``triage`` / ``external_down`` waits.
    """
    outcome = row.get("outcome")
    if not isinstance(outcome, dict):
        return
    existing_st = outcome.get("status")
    if not isinstance(existing_st, dict):
        return
    cov = existing_st.get("coverage") if isinstance(existing_st.get("coverage"), dict) else {}
    if cov.get("state") == "unknown":
        return

    existing_kind = existing_st.get("kind")
    existing_pres = existing_st.get("presentation") if isinstance(existing_st.get("presentation"), dict) else {}
    existing_stripe = existing_pres.get("stripe")
    existing_reasons = (
        [str(r) for r in existing_pres.get("reason_codes") or ()]
        if isinstance(existing_pres.get("reason_codes"), list)
        else []
    )
    if existing_kind == "muted":
        return
    if existing_kind == "running" and "linked_work_running" not in existing_reasons:
        return
    if existing_stripe != "stuck" and existing_kind != "decision":
        return

    action, remaining_items = _evaluate_stuck_outcome_action(
        outcome,
        existing_st,
        existing_kind=existing_kind,
        existing_reasons=existing_reasons,
        owned=owned,
        ext_down=ext_down,
    )
    if action == "trim":
        # Mixed asks: drop only the settled card asks, keep non-card asks red.
        new_outcome = dict(outcome)
        new_st = dict(existing_st)
        new_st["items"] = remaining_items
        if isinstance(new_outcome.get("items"), list):
            new_outcome["items"] = [it for it in new_outcome["items"] if not _is_card_ask_item(it)]
        new_outcome["status"] = new_st
        row["outcome"] = new_outcome
        return
    if action != "clear":
        return

    if not owned:
        new_kind, new_stripe, new_reasons = "done", "done", ["work_settled"]
    elif running_cards:
        new_kind, new_stripe, new_reasons = "running", "waiting", ["linked_work_running"]
    else:
        new_kind, new_stripe, new_reasons = "waiting", "waiting", ["linked_work_open"]

    new_st = _make_outcome_status(
        existing_st,
        row,
        kind=new_kind,
        stripe=new_stripe,
        reason_codes=new_reasons,
        gw=gw,
        prof=prof,
    )
    new_st.pop("items", None)
    if not owned:
        new_st.pop("on", None)
    new_outcome = {**outcome, "kind": new_kind, "status": new_st}
    new_outcome.pop("items", None)
    if not owned:
        new_outcome.pop("on", None)
    row["outcome"] = new_outcome


def _collect_row_owned_cards(
    row: Mapping[str, Any],
    by_sid: Mapping[str, list[dict[str, Any]]],
) -> list[dict[str, Any]]:
    lineage_ids: list[str] = []
    for k in ("id", "_lineage_root_id"):
        v = row.get(k)
        if isinstance(v, str) and v.strip():
            lineage_ids.append(v.strip())
    extra_ids = row.get("_lineage_ids")
    if isinstance(extra_ids, (list, tuple, set)):
        for v in extra_ids:
            if isinstance(v, str) and v.strip():
                lineage_ids.append(v.strip())
    seen_cids: set[str] = set()
    owned: list[dict[str, Any]] = []
    for sid in dict.fromkeys(lineage_ids):
        for c in by_sid.get(sid, ()):
            cid = str(c.get("id") or "")
            if cid and cid not in seen_cids:
                seen_cids.add(cid)
                owned.append(c)
    return owned


def _collect_timed_and_external(
    owned: list[dict[str, Any]],
    *,
    cards_by_id: Mapping[str, dict[str, Any]],
    delivery_by_id: Mapping[str, dict[str, Any]],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], int, int, int]:
    ak = _ak()
    timed_list: list[dict[str, Any]] = []
    ext_cards: list[dict[str, Any]] = []
    ext_count = 0
    ext_unknown = 0
    ext_down = 0

    for c in owned:
        cid = str(c.get("id") or "")
        if not cid:
            continue
        st = str(c.get("status") or "")
        board = ak._card_board_slug(c)
        title = str(c.get("title") or "")
        meta = c.get("metadata") if isinstance(c.get("metadata"), Mapping) else {}
        if st == "running":
            since = (
                ak._parse_iso_epoch_s(c.get("current_run_started_at"))
                or ak._parse_iso_epoch_s(c.get("started_at"))
                or ak._parse_iso_epoch_s(c.get("updated_at"))
            )
            if since is not None and since > 0:
                timed_list.append({"id": f"{board}/{cid}", "title": title, "state": "running", "since": since})
        elif ak._is_human_ask_card(c):
            since = ak._parse_iso_epoch_s(c.get("blocked_at")) or ak._parse_iso_epoch_s(c.get("updated_at"))
            if since is not None and since > 0:
                timed_list.append({"id": f"{board}/{cid}", "title": title, "state": "blocked", "since": since})
        elif st == "scheduled":
            dw = delivery_by_id.get(cid)
            if dw is not None:
                ext = dw["external"]
                ext_state = ext.get("state")
                if ext_state == "external_down":
                    ext_down += 1
                else:
                    ext_count += 1
                    if ext_state == "external_unknown" or ext.get("job") == "unknown":
                        ext_unknown += 1
                ext_cards.append({"task_id": cid, "title": title, "external": ext, "eta": dw["eta"]})
                since = dw.get("waited_since")
                if since is not None and since > 0:
                    timed_list.append({
                        "id": f"{board}/{cid}",
                        "title": title,
                        "state": "waiting",
                        "since": since,
                        "wait_kind": dw["wait_kind"],
                    })
            else:
                _append_producer_wait_timer(c, meta, cid=cid, board=board, title=title, cards_by_id=cards_by_id, timed_list=timed_list)

    return timed_list, ext_cards, ext_count, ext_unknown, ext_down


def _append_producer_wait_timer(
    card: Mapping[str, Any],
    meta: Mapping[str, Any],
    *,
    cid: str,
    board: str,
    title: str,
    cards_by_id: Mapping[str, dict[str, Any]],
    timed_list: list[dict[str, Any]],
) -> None:
    panel = _panel()
    target_cid = panel._extract_card_wake_target(cid, meta, card=card)
    prod = cards_by_id.get(target_cid) if target_cid else None
    if prod and prod.get("status") in ("running", "review"):
        since = panel._aurora_waited_since(card, meta)
        if since is not None and since > 0:
            timed_list.append({"id": f"{board}/{cid}", "title": title, "state": "waiting", "since": since})


def _stamp_blocked_outcome(
    row: dict[str, Any],
    blocked_cards: list[dict[str, Any]],
    *,
    gw: str,
    prof: str,
) -> None:
    ak = _ak()
    row["kanban_blocked"] = len(blocked_cards)
    row["needs_you"] = [
        {
            "kind": "card",
            "ref": f"{ak._card_board_slug(c)}/{c['id']}",
            "question": str(c.get("blocking_question") or ""),
        }
        for c in blocked_cards
    ]
    outcome = row.get("outcome")
    if not isinstance(outcome, dict):
        outcome = {}
        row["outcome"] = outcome
    existing_st = outcome.get("status") if isinstance(outcome.get("status"), dict) else {}
    existing_items = list(existing_st.get("items") or ()) if isinstance(existing_st.get("items"), list) else []
    existing_item_cids = {it.get("card_id") for it in existing_items if isinstance(it, dict)}
    merged_items = list(existing_items)
    for c in blocked_cards:
        if c["id"] not in existing_item_cids:
            merged_items.append({
                "card_id": str(c["id"]),
                "state": "open",
                "kind": "card",
                "board": ak._card_board_slug(c),
                "title": str(c.get("title") or ""),
            })
    outcome["status"] = _make_outcome_status(
        existing_st,
        row,
        kind="decision",
        stripe="stuck",
        reason_codes=["needs_you"],
        gw=gw,
        prof=prof,
        items=merged_items,
    )


def _stamp_external_wait_outcome(
    row: dict[str, Any],
    *,
    ext_down: int,
    gw: str,
    prof: str,
) -> None:
    outcome = row.get("outcome")
    if not isinstance(outcome, dict):
        outcome = {}
        row["outcome"] = outcome
    existing_st = outcome.get("status") if isinstance(outcome.get("status"), dict) else {}
    if existing_st.get("kind") in ("muted", "decision", "running"):
        return
    outcome["status"] = _make_outcome_status(
        existing_st,
        row,
        kind="waiting",
        stripe="stuck" if ext_down else "external",
        reason_codes=["external_down" if ext_down else "external_wait"],
        gw=gw,
        prof=prof,
    )


def _annotate_single_row(
    row: dict[str, Any],
    *,
    now: float,
    by_sid: Mapping[str, list[dict[str, Any]]],
    cards_by_id: Mapping[str, dict[str, Any]],
    delivery_by_id: Mapping[str, dict[str, Any]],
    gw: str,
    prof: str,
) -> None:
    ak = _ak()
    row["kanban_observed_at"] = now
    row.pop("kanban_unknown", None)
    owned = _collect_row_owned_cards(row, by_sid)
    buckets: dict[str, list[dict[str, Any]]] = {
        "running": [],
        "queued": [],
        "parked": [],
        "human_blocked": [],
    }
    for c in owned:
        bucket = ak.classify_aurora_card(c)
        if bucket in buckets:
            buckets[bucket].append(c)

    running_cards = buckets["running"]
    queued_cards = buckets["queued"]
    parked_cards = buckets["parked"]
    blocked_cards = buckets["human_blocked"]
    active_count = len(running_cards) + len(queued_cards) + len(parked_cards)
    waiting_ids = sorted(str(c["id"]) for c in owned if c.get("id"))

    if active_count:
        row["kanban_active"] = active_count
        row["kanban_parked"] = len(parked_cards)
        row["kanban_running"] = len(running_cards)
        row["kanban_queued"] = len(queued_cards)
    else:
        row.pop("kanban_active", None)
        row.pop("kanban_parked", None)
        row.pop("kanban_running", None)
        row.pop("kanban_queued", None)

    if waiting_ids:
        row["kanban_waiting_on"] = waiting_ids[:50]
    else:
        row.pop("kanban_waiting_on", None)

    timed_list, ext_cards, ext_count, ext_unknown, ext_down = _collect_timed_and_external(
        owned,
        cards_by_id=cards_by_id,
        delivery_by_id=delivery_by_id,
    )

    timed_list.sort(key=lambda item: (item["state"] != "running", item["since"], item["id"]))
    if timed_list:
        row["kanban_timed_cards"] = timed_list[:6]
        row["kanban_timed_more"] = max(0, len(timed_list) - 6)
    else:
        row.pop("kanban_timed_cards", None)
        row.pop("kanban_timed_more", None)

    for field, count_val in (
        ("kanban_external", ext_count),
        ("kanban_external_unknown", ext_unknown),
        ("kanban_external_down", ext_down),
    ):
        if count_val:
            row[field] = count_val
        else:
            row.pop(field, None)
    if ext_cards:
        ext_cards.sort(key=lambda item: (item["external"].get("observed_at") or 0, item["task_id"]), reverse=True)
        row["kanban_external_cards"] = ext_cards[:10]
    else:
        row.pop("kanban_external_cards", None)

    if blocked_cards:
        _stamp_blocked_outcome(row, blocked_cards, gw=gw, prof=prof)
    else:
        row.pop("kanban_blocked", None)
        row.pop("needs_you", None)
        _reconcile_stale_card_stuck_outcome(
            row,
            owned=owned,
            running_cards=running_cards,
            ext_down=ext_down,
            gw=gw,
            prof=prof,
        )
        if ext_cards and not running_cards:
            _stamp_external_wait_outcome(row, ext_down=ext_down, gw=gw, prof=prof)


@poller_read_scope
def annotate_kanban_activity_aurora(
    rows: list[dict[str, Any]],
    *,
    display: bool = True,
    client: AuroraKanbanClient | None = None,
    gateway: str | None = None,
    profile: str | None = None,
) -> list[dict[str, Any]]:
    del display
    """Stamp Aurora-backed ``needs_you``, ``kanban_*``, and ``outcome.status`` on session rows (zero SQLite)."""
    if not rows:
        return rows
    ak = _ak()
    cli = client or ak.AuroraKanbanClient()
    cards = ak._cached_open_cards(cli) if client is None else ak.list_all_open_cards(cli)
    gw, prof = (gateway, profile) if (gateway and profile) else ak._resolve_gateway_profile()
    gw = gateway or gw
    prof = profile or prof

    by_sid: dict[str, list[dict[str, Any]]] = {}
    cards_by_id: dict[str, dict[str, Any]] = {}
    delivery_by_id: dict[str, dict[str, Any]] = {}
    for c in cards:
        cid = str(c.get("id") or "")
        if cid:
            cards_by_id[cid] = c
            if c.get("status") == "scheduled":
                dw = ak._aurora_delivery_wait(c)
                if dw is not None:
                    delivery_by_id[cid] = dw
        for sid in ak._card_linked_sessions(c):
            by_sid.setdefault(sid, []).append(c)

    now = time.time()
    for row in rows:
        _annotate_single_row(
            row,
            now=now,
            by_sid=by_sid,
            cards_by_id=cards_by_id,
            delivery_by_id=delivery_by_id,
            gw=gw,
            prof=prof,
        )
    return rows
