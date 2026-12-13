"""Aurora Kanban fleet, lanes, and governors translation helpers.

Topical sibling of ``hermes_cli.aurora_kanban`` — re-exported from ``aurora_kanban``
for full backward compatibility.
"""
from __future__ import annotations

from datetime import UTC, datetime
import socket
import time
from typing import TYPE_CHECKING, Any, Mapping

if TYPE_CHECKING:
    from hermes_cli.aurora_kanban import AuroraKanbanClient


def _ak():
    from hermes_cli import aurora_kanban

    return aurora_kanban


def _worker_load(metadata: Mapping[str, Any], now_ms: int) -> dict[str, Any] | None:
    ak = _ak()
    metrics = metadata.get("metrics") if isinstance(metadata, Mapping) else None
    if not isinstance(metrics, Mapping):
        return None
    at_ms = ak._parse_iso_epoch_ms(metrics.get("at"))
    if at_ms is None:
        return None
    keys = ("cpu_load1", "cpus", "mem_used_pct", "disk_free_gb", "disk_total_gb")
    out: dict[str, Any] = {k: metrics[k] for k in keys if isinstance(metrics.get(k), (int, float))}
    out["at"] = at_ms
    out["stale"] = (now_ms - at_ms) > ak.METRICS_STALE_MS
    return out


def _classify_fleet_cards(
    cards: list[Mapping[str, Any]],
    *,
    paused_lanes: set[str],
    approval_lanes: set[str],
    now_ms: int,
) -> tuple[
    dict[str, list[dict[str, Any]]],
    list[Mapping[str, Any]],
    list[dict[str, Any]],
    list[dict[str, Any]],
]:
    """Partition Aurora cards into running-by-worker, claimable waiting, parked, and held."""
    ak = _ak()
    running_by_worker: dict[str, list[dict[str, Any]]] = {}
    waiting_cards: list[Mapping[str, Any]] = []
    parked_cards: list[dict[str, Any]] = []
    held_cards: list[dict[str, Any]] = []

    for card in cards:
        cid = str(card.get("id") or "")
        status = str(card.get("status") or "")
        lane = str(card.get("lane") or "default")
        lease_owner = card.get("lease_owner") or None
        lease_exp_ms = ak._parse_iso_epoch_ms(card.get("lease_expires_at"))
        lease_live = bool(lease_owner) and (lease_exp_ms is None or lease_exp_ms > now_ms)

        bucket = ak.classify_aurora_card(card)
        if bucket == "running" or lease_live:
            holder = str(lease_owner or "unassigned")
            running_by_worker.setdefault(holder, []).append({
                "board": lane,
                "task": cid,
                "title": str(card.get("title") or ""),
                "started_at": ak._parse_iso_epoch_s(card.get("started_at")),
            })
            continue

        if bucket in ("terminal", "human_blocked") or status in ("blocked", "triage", "todo", "review"):
            continue

        if status == "scheduled":
            meta = card.get("metadata") if isinstance(card.get("metadata"), dict) else {}
            parked_cards.append({
                "board": lane,
                "task": cid,
                "title": str(card.get("title") or ""),
                "status": "scheduled",
                "label": "parked",
                "wait": str(meta.get("wait") or "scheduled"),
            })
            continue

        if status != "ready":
            continue

        _classify_ready_fleet_card(
            card,
            cid=cid,
            lane=lane,
            paused_lanes=paused_lanes,
            approval_lanes=approval_lanes,
            parked_cards=parked_cards,
            held_cards=held_cards,
            waiting_cards=waiting_cards,
        )

    return running_by_worker, waiting_cards, parked_cards, held_cards


def _classify_ready_fleet_card(
    card: Mapping[str, Any],
    *,
    cid: str,
    lane: str,
    paused_lanes: set[str],
    approval_lanes: set[str],
    parked_cards: list[dict[str, Any]],
    held_cards: list[dict[str, Any]],
    waiting_cards: list[Mapping[str, Any]],
) -> None:
    title = str(card.get("title") or "")
    unmet = int(card.get("unmet_dependencies") or 0)
    if unmet > 0:
        parked_cards.append({
            "board": lane,
            "task": cid,
            "title": title,
            "status": "ready",
            "label": "parked",
            "wait": "dependency_wait",
            "unmet_dependencies": unmet,
        })
        return

    meta = card.get("metadata") if isinstance(card.get("metadata"), dict) else {}
    hold_reason: str | None = None
    if lane in paused_lanes:
        hold_reason = "lane_paused"
    elif (lane in approval_lanes or lane == "hermes") and not bool(card.get("human_approved", True)):
        hold_reason = "awaiting_approval"
    elif meta.get("hold_reason"):
        hold_reason = str(meta["hold_reason"])

    if hold_reason is not None:
        held_cards.append({
            "board": lane,
            "task": cid,
            "title": title,
            "status": "ready",
            "hold_reason": hold_reason,
            "lane": lane,
        })
        return

    waiting_cards.append(card)


def _resolve_worker_state(
    worker: Mapping[str, Any] | None,
    *,
    raw_status: str,
    seen_ms: int | None,
    running: list[dict[str, Any]],
    now_ms: int,
) -> tuple[str, str | None]:
    ak = _ak()
    if worker is None:
        return "unknown", "not registered in Aurora control plane"
    if raw_status == "draining":
        if seen_ms is not None and (now_ms - seen_ms) > ak.UNSEEN_MS and not running:
            return "stopped", f"stopped: draining, not seen for {int((now_ms - seen_ms) / 60000)} min"
        return "draining", "draining"
    if raw_status in ("offline", "stopped"):
        return ("lost" if running else "stopped"), f"worker {raw_status}"
    if seen_ms is None:
        return "unknown", "never seen by Aurora control plane"
    if (now_ms - seen_ms) > ak.UNSEEN_MS:
        state = "lost" if running else "asleep"
        return state, f"not seen for {int((now_ms - seen_ms) / 60000)} min"
    return "active", None


def _build_fleet_worker_row(
    name: str,
    worker: Mapping[str, Any] | None,
    *,
    running: list[dict[str, Any]],
    waiting_cards: list[Mapping[str, Any]],
    now_ms: int,
    me: str | None,
) -> dict[str, Any]:
    ak = _ak()
    running.sort(key=lambda r: (r["started_at"] is None, r["started_at"] or 0, r["task"]))
    meta = worker.get("metadata") if isinstance(worker, Mapping) and isinstance(worker.get("metadata"), dict) else {}
    seen_ms = ak._parse_iso_epoch_ms(worker.get("last_seen_at")) if worker else None
    raw_status = str(worker.get("status") or "online") if worker else "unknown"
    caps = list(worker.get("capabilities") or ()) if worker else []
    cap_set = set(caps)
    slots = int(worker["max_slots"]) if worker and isinstance(worker.get("max_slots"), int) else None

    state, reason = _resolve_worker_state(
        worker,
        raw_status=raw_status,
        seen_ms=seen_ms,
        running=running,
        now_ms=now_ms,
    )

    held_machine = state in ("draining", "stopped")
    fit = 0
    ineligible_pool_worker = 0
    for c in waiting_cards:
        req = set(c.get("required_capabilities") or ())
        if req <= cap_set:
            fit += 1
        elif "pool:worker" in req and "pool:worker" not in cap_set:
            ineligible_pool_worker += 1

    ineligible_note = None
    if ineligible_pool_worker > 0:
        if name == "hub" or "machine:hub" in cap_set:
            ineligible_note = "pool:worker cards run on workers, not the hub"
        else:
            ineligible_note = "pool:worker cards run on workers"

    return {
        "name": name,
        "me": bool(me and name == me),
        "state": state,
        "reason": reason,
        "last_seen": seen_ms,
        "hold_reason": (meta.get("hold_reason") or None) if held_machine else None,
        "hold_by": (meta.get("hold_by") or None) if held_machine else None,
        "hold_owner": (meta.get("hold_owner") or None) if held_machine else None,
        "hold_at": ak._parse_iso_epoch_ms(meta.get("hold_at")) if held_machine else None,
        "labels": caps,
        "pinned_only": bool(meta.get("pinned_only", False)),
        "slots": slots,
        "slots_source": "aurora" if slots is not None else None,
        "waiting": fit if worker is not None else None,
        "ineligible": (len(waiting_cards) - fit) if worker is not None else None,
        "ineligible_pool_worker": ineligible_pool_worker if worker is not None else None,
        "ineligible_note": ineligible_note,
        "load": _worker_load(meta, now_ms),
        "running": running,
        "host_type": worker.get("host_type") if worker else None,
        "instance_id": worker.get("instance_id") if worker else None,
    }


def translate_fleet_gateways(
    workers: list[Mapping[str, Any]],
    cards: list[Mapping[str, Any]],
    lanes: list[Mapping[str, Any]] | None = None,
    *,
    now_ms: int | None = None,
    me: str | None = None,
) -> dict[str, Any]:
    """Translate Aurora ``/v1/workers`` + ``/v1/cards`` + ``/v1/lanes`` into the Runners ``gateways`` section.

    Enforces ``t_01a22a04cf933352`` invariants natively:
      - Only genuinely claimable ``ready`` cards (no lease, zero unmet dependencies, unpaused lane,
        human-approved where required, no hold_reason) count as ``waiting``.
      - ``scheduled`` and dependency-blocked cards go into ``parked`` / ``parked_cards``.
      - Paused-lane, awaiting-approval, and held cards go into ``held`` / ``held_cards`` with ``hold_reason``.
      - Per-worker ``waiting`` / ``ineligible`` matches ``required_capabilities <= worker.capabilities``.
      - Non-pool hosts like ``hub`` include ``ineligible_note`` explaining ``pool:worker`` placement.
    """
    now = int(time.time() * 1000) if now_ms is None else int(now_ms)
    lane_map = {str(l["name"]): l for l in (lanes or ()) if l.get("name")}
    paused_lanes = {name for name, l in lane_map.items() if l.get("paused")}
    approval_lanes = {name for name, l in lane_map.items() if l.get("require_human_approval")}

    running_by_worker, waiting_cards, parked_cards, held_cards = _classify_fleet_cards(
        cards,
        paused_lanes=paused_lanes,
        approval_lanes=approval_lanes,
        now_ms=now,
    )

    by_id = {str(w["worker_id"]): w for w in workers if w.get("worker_id")}
    rows = [
        _build_fleet_worker_row(
            name,
            by_id.get(name),
            running=running_by_worker.get(name, []),
            waiting_cards=waiting_cards,
            now_ms=now,
            me=me,
        )
        for name in sorted(set(by_id) | set(running_by_worker))
    ]

    return {
        "state": "ready",
        "source": "aurora",
        "machines": rows,
        "waiting": len(waiting_cards),
        "parked": len(parked_cards),
        "parked_cards": parked_cards,
        "held": len(held_cards),
        "held_cards": held_cards,
    }


def translate_fleet(
    workers: list[Mapping[str, Any]],
    cards: list[Mapping[str, Any]],
    lanes: list[Mapping[str, Any]] | None = None,
    *,
    profile: str = "default",
    ci: dict[str, Any] | None = None,
    now_ms: int | None = None,
    me: str | None = None,
) -> dict[str, Any]:
    """Build the complete ``GET /api/plugins/runners/v1/fleet`` payload from Aurora data."""
    now_dt = datetime.fromtimestamp((now_ms / 1000.0) if now_ms is not None else time.time(), tz=UTC)
    return {
        "contract_version": 1,
        "profile": profile,
        "generated_at": now_dt.isoformat().replace("+00:00", "Z"),
        "gateways": translate_fleet_gateways(workers, cards, lanes, now_ms=now_ms, me=me),
        "ci": ci if ci is not None else {"state": "not_configured", "machines": []},
    }


def build_fleet_gateway_section(
    client: AuroraKanbanClient | None = None,
    *,
    me: str | None = None,
) -> dict[str, Any]:
    ak = _ak()
    cli = client or ak.AuroraKanbanClient()
    workers = cli.list_workers()
    cards = cli.list_cards(include_terminal=False, limit=500)
    lanes = cli.list_lanes()
    return translate_fleet_gateways(
        workers,
        cards,
        lanes,
        me=me or (socket.gethostname() or None),
    )


def get_governors_config(
    *,
    client: AuroraKanbanClient | None = None,
) -> dict[str, Any]:
    ak = _ak()
    cli = client or ak.AuroraKanbanClient()
    lanes = cli.list_lanes()
    workers = cli.list_workers()
    online_slots = sum(int(w.get("max_slots") or 0) for w in workers if w.get("status") == "online")
    return {
        "source": "aurora",
        "control_plane_url": cli.base_url,
        "lanes": lanes,
        "governors": {
            l["name"]: {
                "paused": bool(l.get("paused", False)),
                "daily_card_cap": l.get("daily_card_cap"),
                "daily_token_cap": l.get("daily_token_cap"),
                "require_human_approval": bool(l.get("require_human_approval", False)),
                "target_share_pct": int(l.get("target_share_pct") or 0),
                "running": int(l.get("running") or 0),
                "ready": int(l.get("ready") or 0),
                "blocked": int(l.get("blocked") or 0),
            }
            for l in lanes
            if l.get("name")
        },
        "fleet_max_slots": online_slots,
        "online_workers": sum(1 for w in workers if w.get("status") == "online"),
    }


_LANE_STATUS_KEYS: tuple[str, ...] = (
    "you",
    "ext",
    "gate",
    "worker",
    "run",
    "dep",
    "park",
    "triage",
    "other",
)


def _lane_used_today(meta: Mapping[str, Any]) -> int | None:
    raw = meta.get("distinct_cards_today")
    if raw is None:
        raw = meta.get("daily_cards_used")
    return int(raw) if raw is not None else None


def _lane_is_capped(meta: Mapping[str, Any]) -> bool:
    if bool(meta.get("capped")):
        return True
    cap = meta.get("daily_card_cap")
    used = _lane_used_today(meta)
    return cap is not None and used is not None and used >= int(cap)


def _lane_hold_reason(meta: Mapping[str, Any], card: Mapping[str, Any], lane_name: str) -> str | None:
    if card.get("queue_reason"):
        return str(card["queue_reason"])
    hold = card.get("admission_hold")
    if isinstance(hold, Mapping) and hold.get("summary"):
        return str(hold["summary"])
    if bool(meta.get("paused", False)):
        return f"lane {lane_name} is paused"
    if bool(meta.get("require_human_approval", False)) and not card.get("human_approved", True):
        return f"lane {lane_name} requires human approval"
    if _lane_is_capped(meta):
        cap = meta.get("daily_card_cap")
        used = _lane_used_today(meta)
        if cap is not None and used is not None:
            return f"lane {lane_name} hit daily card cap ({used}/{int(cap)}, resets 00:00Z)"
        return f"lane {lane_name} hit daily card cap (resets 00:00Z)"
    if bool(meta.get("concurrency_capped", False)):
        max_conc = meta.get("max_concurrent_runs")
        set_by = meta.get("max_concurrent_runs_set_by")
        suffix = f" (set by {set_by})" if set_by else ""
        if max_conc is not None:
            return f"lane {lane_name} hit concurrency cap (max {int(max_conc)}w){suffix}"
        return f"lane {lane_name} hit concurrency cap{suffix}"
    return None


def _classify_lane_card(
    card: Mapping[str, Any],
    *,
    lane_name: str,
    paused: bool,
    req_approval: bool,
    capped: bool = False,
    concurrency_capped: bool = False,
    gw: str,
    prof: str,
) -> tuple[str, str, dict[str, Any] | None]:
    """Return ``(status_bucket, counter_kind, attention_row_or_none)`` for one open card."""
    ak = _ak()
    bucket = ak.classify_aurora_card(card)
    if bucket == "running":
        return "run", "running", None
    if bucket == "human_blocked":
        board_slug = ak._card_board_slug(card)
        linked_sids = ak._card_linked_sessions(card)
        links = [{"chat_gateway": gw, "chat_profile": prof, "chat_session": sid} for sid in linked_sids]
        attn = {
            "id": str(card["id"]),
            "key": f"{board_slug}/{card['id']}",
            "title": str(card.get("title") or ""),
            "lane": lane_name,
            "links": links,
            "unlinked": not links,
            "target": {"gateway": gw, "profile": prof, "board": board_slug},
        }
        return "you", "blocked", attn
    if bucket == "queued":
        if paused or capped or concurrency_capped or (req_approval and not card.get("human_approved", True)):
            return "gate", "held", None
        return "worker", "ready", None
    st = str(card.get("status") or "todo")
    bk = str(card.get("block_kind") or "").strip().lower()
    if bk == "dependency" or int(card.get("unmet_dependencies") or 0) > 0:
        return "dep", "not_ready", None
    if st == "scheduled" or (st == "blocked" and bk == "time"):
        return "park", "not_ready", None
    if st == "triage":
        return "triage", "not_ready", None
    return "other", "not_ready", None


def _summarize_lane(
    name: str,
    meta: Mapping[str, Any],
    cards: list[Mapping[str, Any]],
    *,
    gw: str,
    prof: str,
    fleet_cap: int,
    fleet_running: int,
    idle_lanes: list[str],
    total_status: dict[str, int],
    gates_out: list[dict[str, Any]],
    attention_rows: list[dict[str, Any]],
) -> dict[str, Any]:
    paused = bool(meta.get("paused", False))
    req_approval = bool(meta.get("require_human_approval", False))
    share_pct = int(meta.get("target_share_pct") or 0)
    cap_day = meta.get("daily_card_cap")
    admitted_today = _lane_used_today(meta) or 0
    capped = _lane_is_capped(meta)
    cap_resets_at = meta.get("cap_resets_at")
    raw_max_workers = meta.get("max_concurrent_runs")
    max_workers = int(raw_max_workers) if raw_max_workers is not None else None
    max_conc_set_by = meta.get("max_concurrent_runs_set_by")
    max_conc_reason = meta.get("max_concurrent_runs_reason")
    max_conc_expires_at = meta.get("max_concurrent_runs_expires_at")
    running_cards_in_lane = sum(1 for c in cards if str(c.get("status") or "") == "running")
    concurrency_capped = bool(meta.get("concurrency_capped", False)) or (
        max_workers is not None and running_cards_in_lane >= max_workers
    )
    l_status = dict.fromkeys(_LANE_STATUS_KEYS, 0)
    counts = {"running": 0, "ready": 0, "blocked": 0, "held": 0, "not_ready": 0}

    for card in cards:
        bucket, kind, attn = _classify_lane_card(
            card,
            lane_name=name,
            paused=paused,
            req_approval=req_approval,
            capped=capped,
            concurrency_capped=concurrency_capped,
            gw=gw,
            prof=prof,
        )
        l_status[bucket] += 1
        total_status[bucket] += 1
        counts[kind] += 1
        if attn is not None:
            attention_rows.append(attn)

    running_n = counts["running"]
    ready_n = counts["ready"]
    held_n = counts["held"]
    not_ready_n = counts["not_ready"]

    if running_n == 0 and ready_n == 0:
        idle_lanes.append(name)
    lane_holds: list[dict[str, Any]] = []
    if concurrency_capped and max_workers is not None:
        by_suffix = f" ({max_conc_set_by})" if max_conc_set_by else ""
        lane_holds.append({
            "id": "lane_max_workers",
            "group": "lane_dial",
            "name": f"max {max_workers}w{by_suffix}",
            "count": held_n,
            "cap": max_workers,
            "set_by": max_conc_set_by,
            "reason": max_conc_reason,
            "expires_at": max_conc_expires_at,
        })
    if held_n > 0:
        gate_kind = (
            "lane_paused"
            if paused
            else (
                "lane_gate"
                if req_approval
                else ("lane_cap" if capped else ("lane_max_workers" if concurrency_capped else "lane_gate"))
            )
        )
        gate_entry: dict[str, Any] = {
            "lane": name,
            "kind": gate_kind,
            "count": held_n,
            "linked": 0,
            "unlinked": {},
            "admitted_today": admitted_today,
            "admit_per_day": cap_day,
            "cap_resets_at": cap_resets_at,
        }
        if gate_kind == "lane_max_workers":
            gate_entry["max_workers"] = max_workers
            gate_entry["set_by"] = max_conc_set_by
            gate_entry["reason"] = max_conc_reason
            gate_entry["expires_at"] = max_conc_expires_at
        gates_out.append(gate_entry)

    fair_cap = max(1, round(fleet_cap * (share_pct / 100.0))) if fleet_cap and share_pct else fleet_cap
    strip_cap = max_workers if max_workers is not None else fair_cap
    strip_cap_kind = "max" if max_workers is not None else "fair share"
    return {
        "name": name,
        "share": share_pct,
        "paused": paused,
        "capped": capped,
        "concurrency_capped": concurrency_capped,
        "gated": paused or capped or concurrency_capped or req_approval,
        "admitted_today": admitted_today,
        "admit_per_day": cap_day,
        "cap_resets_at": cap_resets_at,
        "max_workers": max_workers,
        "limits": {"max_workers": max_workers},
        "holds": lane_holds,
        "max_concurrent_runs_set_by": max_conc_set_by,
        "max_concurrent_runs_reason": max_conc_reason,
        "max_concurrent_runs_expires_at": max_conc_expires_at,
        "daily_token_cap": meta.get("daily_token_cap"),
        "require_human_approval": req_approval,
        "running": running_n,
        "ready": ready_n,
        "held": held_n,
        "blocked_on_you": l_status["you"],
        "not_ready": not_ready_n,
        "open": len(cards),
        "done": 0,
        "status": l_status,
        "gates": [g for g in gates_out if g["lane"] == name],
        "strip": {
            "run": running_n,
            "cap": strip_cap,
            "in_share": min(running_n, strip_cap),
            "over": max(0, running_n - strip_cap),
            "wait": {k: v for k, v in l_status.items() if k not in ("you", "run") and v},
            "cap_kind": strip_cap_kind,
            "fleet_running": fleet_running,
            "idle_lanes": [n for n in idle_lanes if n != name],
        },
    }


def get_lanes_view(
    *,
    hours: float = 6.0,
    window: str = "6h",
    expanded: bool = False,
    client: AuroraKanbanClient | None = None,
    gateway: str | None = None,
    profile: str | None = None,
) -> dict[str, Any]:
    """Translate Aurora ``/v1/lanes`` + ``/v1/cards`` + ``/v1/workers`` into ``plugins/lanes`` ``/v1/lanes`` shape."""
    ak = _ak()
    cli = client or ak.AuroraKanbanClient()
    lanes_raw = cli.list_lanes()
    open_cards = cli.list_cards(include_terminal=False, limit=500)
    workers = cli.list_workers()
    gw, prof = (gateway, profile) if (gateway and profile) else ak._resolve_gateway_profile()
    gw = gateway or gw
    prof = profile or prof

    online_workers = [w for w in workers if w.get("status") == "online"]
    fleet_cap = sum(int(w.get("max_slots") or 0) for w in online_workers)
    fleet_running = sum(int(w.get("active_slots") or 0) for w in online_workers)

    total_status = dict.fromkeys(_LANE_STATUS_KEYS, 0)
    lanes_out: dict[str, dict[str, Any]] = {}
    gates_out: list[dict[str, Any]] = []
    attention_rows: list[dict[str, Any]] = []
    lane_meta = {str(l["name"]): l for l in lanes_raw if l.get("name")}
    all_names = list(dict.fromkeys([*lane_meta.keys(), *(str(c.get("lane") or "default") for c in open_cards)]))

    by_lane: dict[str, list[Mapping[str, Any]]] = {n: [] for n in all_names}
    for c in open_cards:
        by_lane.setdefault(str(c.get("lane") or "default"), []).append(c)

    idle_lanes: list[str] = []
    for name in all_names:
        lanes_out[name] = _summarize_lane(
            name,
            lane_meta.get(name, {}),
            by_lane.get(name, []),
            gw=gw,
            prof=prof,
            fleet_cap=fleet_cap,
            fleet_running=fleet_running,
            idle_lanes=idle_lanes,
            total_status=total_status,
            gates_out=gates_out,
            attention_rows=attention_rows,
        )

    return {
        "configured": True,
        "source": "aurora",
        "planner": {
            "source": "aurora",
            "mode": "control-plane",
            "updated_at": datetime.now(UTC).isoformat(),
        },
        "hours": hours,
        "window": window,
        "lanes": lanes_out,
        "status": total_status,
        "gates": gates_out,
        "attention": {"available": True, "rows": attention_rows},
        "sessions": {},
        "totals": {
            "running": sum(l["running"] for l in lanes_out.values()),
            "ready": sum(l["ready"] for l in lanes_out.values()),
            "held": sum(l["held"] for l in lanes_out.values()),
            "blocked_on_you": total_status["you"],
            "not_ready": sum(l["not_ready"] for l in lanes_out.values()),
            "open": len(open_cards),
            "fleet_cap": fleet_cap,
            "fleet_running": fleet_running,
        },
        "sidebar": {
            "idle_lanes": idle_lanes,
            "fleet_cap": fleet_cap,
            "fleet_running": fleet_running,
            "cost_today": None,
        },
        "governors": {
            "available": True,
            "state": "held" if sum(l["held"] for l in lanes_out.values()) > 0 else "healthy",
            "source": "aurora",
            "held_total": sum(l["held"] for l in lanes_out.values()),
            "rows": [
                {
                    "lane": l["name"],
                    "paused": l["paused"],
                    "capped": l["capped"],
                    "admitted_today": l["admitted_today"],
                    "admit_per_day": l["admit_per_day"],
                    "cap_resets_at": l["cap_resets_at"],
                    "require_human_approval": l["require_human_approval"],
                    "running": l["running"],
                    "ready": l["ready"],
                    "held": l["held"],
                }
                for l in lanes_out.values()
            ],
            "scope": list(lanes_out.keys()),
        },
        "flow_complete": True,
        "flow_error": "",
        "summary_complete": True,
        "cards": [ak.translate_card(c) for c in open_cards] if expanded else [],
    }


def get_lanes_held(lane: str | None = None, *, client: AuroraKanbanClient | None = None) -> dict[str, Any]:
    ak = _ak()
    cli = client or ak.AuroraKanbanClient()
    lanes_by_name = {str(l["name"]): l for l in cli.list_lanes() if l.get("name")}
    cards = cli.list_cards(status="ready", lane=lane, include_terminal=False, limit=200)
    held_rows: list[dict[str, Any]] = []
    for c in cards:
        if ak.classify_aurora_card(c) != "queued":
            continue
        ln = str(c.get("lane") or "default")
        meta = lanes_by_name.get(ln, {})
        if (
            meta.get("paused")
            or _lane_is_capped(meta)
            or bool(meta.get("concurrency_capped", False))
            or (meta.get("require_human_approval") and not c.get("human_approved", True))
        ):
            row_out: dict[str, Any] = {
                "id": c["id"],
                "title": c.get("title") or "",
                "lane": ln,
                "created_at": ak._parse_iso_epoch_s(c.get("created_at")),
            }
            reason = _lane_hold_reason(meta, c, ln)
            if reason:
                row_out["reason"] = reason
            held_rows.append(row_out)
    return {"cards": held_rows, "source": "aurora"}


def update_lane_from_plugin(
    lane: str,
    body: Mapping[str, Any],
    *,
    client: AuroraKanbanClient | None = None,
) -> dict[str, Any]:
    ak = _ak()
    cli = client or ak.AuroraKanbanClient()
    payload: dict[str, Any] = {}
    if "share" in body and body["share"] is not None:
        payload["target_share_pct"] = int(body["share"])
    if "paused" in body and body["paused"] is not None:
        payload["paused"] = bool(body["paused"])
    if "admit_per_day" in body:
        if body["admit_per_day"] is None:
            payload["clear_daily_card_cap"] = True
        else:
            payload["daily_card_cap"] = int(body["admit_per_day"])
    if "max_workers" in body:
        if body["max_workers"] is not None:
            raise ValueError("Lanes are uncapped; numeric concurrency caps are not supported")
        from hermes_cli.lanes import policy

        current = policy.view(cli, lane)
        policy.set_policy(
            cli, lane=lane, changes={"throttle.cap": None},
            reason=str(body.get("reason") or "Clear obsolete lane concurrency cap"),
            session_id="lanes-plugin", expected_revision=current["revision"], dry_run=False,
        )
    if body.get("reason") and payload:
        payload["reason"] = str(body["reason"])
    if payload:
        payload.setdefault("actor", "lanes-plugin")
        try:
            cli.upsert_lane(lane, payload)
        except ak.AuroraKanbanError as exc:
            if exc.status_code == 404:
                raise ValueError(f"unknown lane: {lane}") from exc
            raise
    return get_lanes_view(client=cli)


def get_fleet(
    client: AuroraKanbanClient | None = None,
    *,
    profile: str = "default",
    ci: dict[str, Any] | None = None,
    me: str | None = None,
) -> dict[str, Any]:
    ak = _ak()
    cli = client or ak.AuroraKanbanClient()
    workers = cli.list_workers()
    cards = cli.list_cards(include_terminal=False, limit=500)
    lanes = cli.list_lanes()
    return translate_fleet(
        workers,
        cards,
        lanes,
        profile=profile,
        ci=ci,
        me=me or (socket.gethostname() or None),
    )
