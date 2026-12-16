"""Aurora Control Plane delegation for ``plugins/kanban/dashboard/plugin_api.py``.

When ``aurora_kanban.is_enabled()`` is active, Aurora owns Kanban cards and lanes.
Direct SQLite connections to ``~/.hermes/kanban.db`` are forbidden (``kanban_db_connect``
raises ``_AURORA_SQLITE_WRITE_REFUSED``), and **no local SQLite fallback is permitted**:
every endpoint either translates through ``AuroraKanbanClient`` or fails closed with a
structured ``HTTPException`` (4xx/409/503).
"""

from __future__ import annotations

import asyncio
import logging
import time
from typing import Any, Callable, Mapping, Optional, Sequence

from fastapi import HTTPException, WebSocket, WebSocketDisconnect

from hermes_cli import aurora_kanban as ak
from hermes_cli.aurora_kanban import get_board_display_snapshot, get_board_snapshot
from hermes_cli import kanban_db, kanban_workflow
from hermes_cli.aurora_kanban_common import parse_iso_epoch_ms, parse_iso_epoch_s
from hermes_cli.aurora_read_cache import poller_reads
from hermes_cli.config import get_hermes_home
from hermes_cli.control_plane import ControlPlaneError
from hermes_cli.swr_cache import SWRCache

log = logging.getLogger("plugins.kanban.dashboard.plugin_api")

_AURORA_BOARD_SWR_CACHE = SWRCache(
    fresh_ttl_s=2.5,
    stale_ttl_s=30.0,
    max_entries=8,
    should_cache=lambda v: isinstance(v, dict),
    name="kanban_aurora_board",
)
_AURORA_BOARDS_SWR_CACHE = SWRCache(
    fresh_ttl_s=10.0,
    stale_ttl_s=300.0,
    max_entries=64,
    should_cache=lambda v: isinstance(v, dict),
    name="kanban_aurora_boards",
)
_AURORA_STATS_SWR_CACHE = SWRCache(
    fresh_ttl_s=10.0,
    stale_ttl_s=300.0,
    max_entries=64,
    should_cache=lambda v: isinstance(v, dict),
    name="kanban_aurora_stats",
)


def invalidate_aurora_read_caches() -> None:
    _AURORA_BOARD_SWR_CACHE.invalidate()
    _AURORA_BOARDS_SWR_CACHE.invalidate()
    _AURORA_STATS_SWR_CACHE.invalidate()

BOARD_COLUMNS: tuple[str, ...] = tuple(kanban_workflow.DEFAULT_WORKFLOW.keys())
_ALLOWED_PATCH_STATUSES: frozenset[str] = frozenset({*BOARD_COLUMNS, "archived"})
_RUNNING_DIRECT_MSG = "Cannot set status to 'running' directly; use the dispatcher/claim path"
_AURORA_ERRORS = (ak.AuroraKanbanError, ControlPlaneError, OSError, ValueError, TypeError, KeyError, RuntimeError)


def is_enabled() -> bool:
    return bool(ak.is_enabled())


def _raise_aurora_http(op: str, exc: Exception) -> None:
    if isinstance(exc, HTTPException):
        raise exc
    status = getattr(exc, "status", None)
    if status == 404:
        raise HTTPException(status_code=404, detail=f"Card not found ({op})") from exc
    if isinstance(status, int) and 400 <= status < 500:
        raise HTTPException(status_code=status, detail=str(exc)) from exc
    if isinstance(exc, ValueError):
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    log.error("aurora_kanban %s failed (no SQLite fallback): %s", op, exc)
    raise HTTPException(status_code=503, detail=f"Aurora kanban {op} unavailable: {exc}") from exc


def _call(op: str, fn: Callable[[ak.AuroraKanbanClient], Any]) -> Any:
    if not is_enabled():
        return None
    try:
        return fn(ak.AuroraKanbanClient())
    except _AURORA_ERRORS as exc:
        _raise_aurora_http(op, exc)
        return None


def _call_write(op: str, fn: Callable[[ak.AuroraKanbanClient], Any]) -> Any:
    if not is_enabled():
        return None
    try:
        res = fn(ak.AuroraKanbanClient())
    except _AURORA_ERRORS as exc:
        _raise_aurora_http(op, exc)
        return None
    invalidate_aurora_read_caches()
    return res


def refuse_local_only(op: str, *, status_code: int = 409) -> None:
    """Fail closed when a SQLite-only route is called while Aurora owns Kanban."""
    if is_enabled():
        raise HTTPException(
            status_code=status_code,
            detail=f"Aurora owns the Kanban board; local SQLite {op} is disabled.",
        )


def _lane_filter(board: Optional[str]) -> Optional[str]:
    norm = (board or "default").strip()
    return None if (not norm or norm == "default") else norm


def _matches_workflow_filters(
    card: Mapping[str, Any],
    workflow_template_id: Optional[str],
    current_step_key: Optional[str],
) -> bool:
    raw_meta = card.get("metadata")
    meta = raw_meta if isinstance(raw_meta, Mapping) else {}
    if workflow_template_id is not None:
        wf = card.get("workflow_template_id", meta.get("workflow_template_id"))
        if wf != workflow_template_id:
            return False
    if current_step_key is not None:
        step = card.get("current_step_key", meta.get("current_step_key"))
        if step != current_step_key:
            return False
    return True


def _empty_counts() -> dict[str, int]:
    return {col: 0 for col in (*BOARD_COLUMNS, "archived")}


def _board_summary(item: dict[str, Any], raw: Mapping[str, Any]) -> dict[str, Any]:
    """Keep board badges/state; do not repeat drawer defaults per card."""
    metadata = item["metadata"]
    item["metadata"] = {key: metadata[key] for key in (
        "role", "non_blocking", "workflow_template_id", "current_step_key",
    ) if key in metadata}
    item["metadata_omitted"] = True
    item["body"] = item["body"][:120]
    if raw.get("body_truncated") or len(str(raw.get("body") or "")) > 120:
        item["body_truncated"] = True
    # Attention is derived by translate_card before dropping drawer-only evidence.
    # Holds/waits and admission receipts can contain entire prompts/checkpoints.
    for key in ("latest_summary", "queue_reason"):
        if isinstance(item.get(key), str):
            item[key] = item[key][:240]
    request = item.get("human_request")
    if isinstance(request, Mapping):
        item["human_request"] = {
            "kind": request.get("kind"),
            "question": str(request.get("question") or "")[:240],
            "choices": [{key: choice[key] for key in ("id", "label") if key in choice}
                        for choice in request.get("choices", ()) if isinstance(choice, Mapping)],
        }
    item.pop("admission_hold", None)
    for key in ("holds", "waits"):
        if isinstance(raw.get(key), list):
            item[key] = [{field: entry[field] for field in ("id", "kind", "title") if field in entry}
                         for entry in raw[key] if isinstance(entry, Mapping)]
    for key in ("circuit_breaker", "is_deferred",
                "effectively_deferred", "transitively_stuck", "stranded_dependency"):
        if key in raw:
            item[key] = raw[key]
    if isinstance(item.get("circuit_breaker"), Mapping):
        item["circuit_breaker"] = {"tripped": bool(item["circuit_breaker"].get("tripped"))}
    item["age"] = {key: value for key, value in item["age"].items() if value is not None}
    for key in ("consecutive_failures", "unmet_dependencies", "comment_count"):
        if not item.get(key):
            item.pop(key, None)
    # These belong to task detail, not the board render contract.
    for key in ("result", "last_failure_error", "max_runtime_seconds", "max_retries",
                "workspace_kind", "branch_name", "created_by"):
        item.pop(key, None)
    return {key: value for key, value in item.items()
            if value is not None and value != [] and value != {}}


def translate_board(
    cards: Sequence[Mapping[str, Any]],
    lanes: Sequence[Mapping[str, Any]] | None = None,
    *,
    board: str = "default",
    tenant: Optional[str] = None,
    include_archived: bool = False,
    workflow_template_id: Optional[str] = None,
    current_step_key: Optional[str] = None,
    done_limit: int = 80,
    done_total: Optional[int] = None,
    tenants: Sequence[str] = (),
    assignees: Sequence[str] = (),
    now_s: Optional[int] = None,
) -> dict[str, Any]:
    now = int(time.time()) if now_s is None else int(now_s)
    columns: dict[str, list[dict[str, Any]]] = {col: [] for col in BOARD_COLUMNS}
    if include_archived:
        columns["archived"] = []

    tenants_set: set[str] = set(tenants)
    assignees_set: set[str] = set(assignees) | set(kanban_db.list_profiles_on_disk())
    board_norm = (board or "default").strip() or "default"
    seen_ids: set[str] = set()

    for raw in cards:
        cid = str(raw.get("id") or "")
        if cid:
            if cid in seen_ids:
                continue
            seen_ids.add(cid)
        raw_lane = str(raw.get("lane") or "default")
        if board_norm != "default" and raw_lane != board_norm:
            continue
        raw_tenant = raw.get("tenant") or raw_lane
        tenants_set.add(str(raw_tenant))
        if raw.get("assignee") and raw.get("status") not in ("archived", "cancelled"):
            assignees_set.add(str(raw["assignee"]))
        if tenant is not None and raw_tenant != tenant:
            continue
        if not _matches_workflow_filters(raw, workflow_template_id, current_step_key):
            continue
        status = str(raw.get("status") or "todo")
        if status in ("archived", "cancelled"):
            if not include_archived:
                continue
            bucket = "archived"
        else:
            bucket = status if status in columns else "todo"

        item = ak.translate_card(raw, now_s=now)
        # Board rows are previews, including the unlimited history traversal.
        # Derive attention/routing before discarding detail-only metadata. The
        # drawer fetches the full record independently.
        item = _board_summary(item, raw)
        if status == "cancelled":
            item["status"] = "archived"
            item["aurora_status"] = status
        columns[bucket].append(item)

    for tasks in columns.values():
        tasks.sort(key=lambda d: (-d["priority"], d["created_at"] or 0, d["id"]))
    columns["done"].sort(key=lambda d: d["id"], reverse=True)
    columns["done"].sort(key=lambda d: (d.get("completed_at") is None, -(d.get("completed_at") or 0)))
    done_total = len(columns["done"]) if done_total is None else done_total
    if done_limit > 0 and done_total > done_limit:
        columns["done"] = columns["done"][:done_limit]

    columns_out: list[dict[str, Any]] = []
    for name, tasks in columns.items():
        col: dict[str, Any] = {"name": name, "tasks": tasks}
        if name == "done":
            col["total"] = done_total
            col["omitted"] = done_total - len(tasks)
        columns_out.append(col)

    out: dict[str, Any] = {
        "columns": columns_out,
        "tenants": sorted(tenants_set),
        "assignees": sorted(assignees_set),
        "latest_event_id": 0,
        "now": now,
        "source": "aurora",
        "done_total": done_total,
        "done_truncated": done_total > len(columns["done"]),
    }
    if lanes is not None:
        out["lanes"] = list(lanes)
    return out


def translate_boards(
    lanes: list[Mapping[str, Any]],
    cards: list[Mapping[str, Any]],
    *,
    current: str = "default",
) -> dict[str, Any]:
    all_counts = _empty_counts()
    by_lane_counts: dict[str, dict[str, int]] = {}
    for card in cards:
        status = str(card.get("status") or "todo")
        bucket = status if status in all_counts else ("archived" if status == "cancelled" else "todo")
        all_counts[bucket] += 1
        lane_name = str(card.get("lane") or "default")
        lane_counts = by_lane_counts.setdefault(lane_name, _empty_counts())
        lane_counts[bucket] += 1

    lane_meta_by_name = {str(l["name"]): l for l in lanes if l.get("name")}
    slugs = ["default", *(n for n in sorted(set(lane_meta_by_name) | set(by_lane_counts)) if n != "default")]
    boards_out: list[dict[str, Any]] = []
    for slug in slugs:
        meta = lane_meta_by_name.get(slug, {})
        counts = dict(all_counts if slug == "default" else by_lane_counts.get(slug, _empty_counts()))
        if not cards and meta:
            counts["running"] = int(meta.get("running") or 0)
            counts["ready"] = int(meta.get("ready") or 0)
            counts["blocked"] = int(meta.get("blocked") or 0)
        total = sum(n for st, n in counts.items() if st != "archived")
        boards_out.append({
            "slug": slug,
            "name": "Default" if slug == "default" else slug,
            "description": "All Aurora control-plane cards" if slug == "default" else f"Aurora lane {slug}",
            "is_current": slug == current,
            "counts": counts,
            "total": total,
            "default_workdir": None,
            "default_workspace_kind": "scratch",
            "archived": False,
            "color": None,
            "icon": None,
            "project_id": None,
            "project_name": None,
            "paused": bool(meta.get("paused", False)),
            "target_share_pct": int(meta.get("target_share_pct", 100 if slug == "default" else 0)),
            "daily_card_cap": meta.get("daily_card_cap"),
            "daily_token_cap": meta.get("daily_token_cap"),
            "require_human_approval": bool(meta.get("require_human_approval", False)),
        })
    return {"boards": boards_out, "current": current, "source": "aurora"}


def try_get_board(
    *,
    board: Optional[str],
    tenant: Optional[str],
    include_archived: bool,
    workflow_template_id: Optional[str],
    current_step_key: Optional[str],
    done_limit: int = 80,
) -> Optional[dict[str, Any]]:
    def _compute() -> Optional[dict[str, Any]]:
        # Cache the rendered response, not the multi-megabyte raw inventory.
        # A refresh reads fresh input so layered caches cannot renew old data.
        done_total = None
        choices = {}
        if not include_archived and done_limit > 0:
            snapshot = get_board_display_snapshot(
                board=board, done_limit=done_limit, tenant=tenant,
                workflow_template_id=workflow_template_id, current_step_key=current_step_key,
            )
            if snapshot is None:
                return None
            cards, done_total = snapshot["cards"], snapshot["done_total"]
            choices = {"tenants": snapshot["tenants"], "assignees": snapshot["assignees"]}
            lanes = snapshot["lanes"]
        else:
            cards = get_board_snapshot(board=board)
            lanes = ak.AuroraKanbanClient().list_lanes() if cards is not None else []
        if cards is None:
            return None
        return translate_board(
            cards,
            lanes,
            board="default",
            tenant=tenant,
            include_archived=bool(include_archived),
            workflow_template_id=workflow_template_id,
            current_step_key=current_step_key,
            done_limit=int(done_limit),
            done_total=done_total,
            **choices,
        )

    try:
        scope = ak.board_snapshot_cache_key(board=board)
        if scope is None:
            return None
        key = (scope, tenant, bool(include_archived), workflow_template_id, current_step_key, int(done_limit))
        return _AURORA_BOARD_SWR_CACHE.get_or_compute(key, _compute)
    except _AURORA_ERRORS as exc:
        _raise_aurora_http("get_board", exc)
        return None


def try_list_boards(current: str) -> Optional[dict[str, Any]]:
    def _run(cli: ak.AuroraKanbanClient) -> dict[str, Any]:
        with poller_reads():
            lanes = cli.list_lanes()
            open_cards = cli.list_board_cards(include_terminal=False)
        return translate_boards(lanes, open_cards, current=current or "default")

    if not is_enabled():
        return None
    cache_key = (str(get_hermes_home()), current or "default")
    return _AURORA_BOARDS_SWR_CACHE.get_or_compute(cache_key, lambda: _call("get_boards", _run))


def try_get_task(
    task_id: str,
    *,
    run_state_type: Optional[str] = None,
    run_state_name: Optional[str] = None,
) -> Optional[dict[str, Any]]:
    if not is_enabled():
        return None
    if (run_state_type is None) ^ (run_state_name is None):
        raise HTTPException(status_code=400, detail="run_state_type and run_state_name must be passed together or omitted")
    if run_state_type not in (None, "status", "outcome"):
        raise HTTPException(status_code=400, detail="run_state_type must be 'status' or 'outcome'")

    def _run(cli: ak.AuroraKanbanClient) -> dict[str, Any]:
        detail = ak.get_card_detail(task_id, client=cli, preview_chars=0)
        parent_ids = [str(p["id"]) for p in detail.get("parents") or () if isinstance(p, Mapping) and p.get("id")]
        detail.setdefault("links", {"parents": parent_ids, "children": []})
        detail.setdefault("link_tasks", [])
        detail.setdefault("child_results", [])
        if run_state_type is not None:
            detail["runs"] = [r for r in detail.get("runs") or () if str(r.get(run_state_type) or "") == run_state_name]
        return detail

    return _call(f"get_task({task_id})", _run)


def try_create_task(payload: Any, board: Optional[str]) -> Optional[dict[str, Any]]:
    def _run(cli: ak.AuroraKanbanClient) -> dict[str, Any]:
        fields = payload.model_dump()
        lane = _lane_filter(board) or fields.get("tenant") or "default"
        initial_status = "triage" if fields.get("triage") else "ready"
        res = ak.create_card_from_fields(
            title=payload.title,
            body=fields.get("body") or "",
            lane=lane,
            status=initial_status,
            priority=int(fields.get("priority") or 0),
            created_by="dashboard",
            assignee=fields.get("assignee"),
            skills=fields.get("skills") or [],
            model_override=fields.get("model_override"),
            provider_override=fields.get("provider_override"),
            reasoning_effort=fields.get("reasoning_effort"),
            workspace_kind=fields.get("workspace_kind") or "scratch",
            depends_on=list(fields.get("parents") or ()),
            idempotency_key=fields.get("idempotency_key"),
            extra_fields={
                "tenant": fields.get("tenant"),
                "project_id": fields.get("project_id"),
                "max_runtime_seconds": fields.get("max_runtime_seconds"),
            },
            client=cli,
        )
        created_card = res.get("card")
        task_out = ak.translate_card(created_card, preview_chars=0) if isinstance(created_card, Mapping) and created_card else res["task"]
        return {"task": task_out, "source": "aurora"}

    return _call_write("create_task", _run)


def _validate_patch_fields(fields: dict[str, Any]) -> None:
    status = fields.get("status")
    if status == "running":
        raise HTTPException(status_code=400, detail=_RUNNING_DIRECT_MSG)
    if status is not None and status not in _ALLOWED_PATCH_STATUSES:
        raise HTTPException(status_code=400, detail=f"unknown status: {status}")
    if "title" in fields and fields["title"] is not None and not str(fields["title"]).strip():
        raise HTTPException(status_code=400, detail="title cannot be empty")


def try_update_task(task_id: str, payload: Any) -> Optional[dict[str, Any]]:
    if not is_enabled():
        return None
    raw = payload.model_dump(exclude_unset=True)
    _validate_patch_fields(raw)

    def _run(cli: ak.AuroraKanbanClient) -> dict[str, Any]:
        patch_fields: dict[str, Any] = {
            k: v
            for k, v in raw.items()
            if v is not None and k not in {"clear_model_override", "clear_reasoning_effort", "block_reason", "summary"}
        }
        if raw.get("block_reason"):
            patch_fields["blocking_question"] = raw["block_reason"]
        if raw.get("clear_model_override"):
            patch_fields["model_override"] = ""
            patch_fields["provider_override"] = ""
        if raw.get("clear_reasoning_effort"):
            patch_fields["reasoning_effort"] = ""
        archive_requested = patch_fields.get("status") == "archived"
        if archive_requested:
            patch_fields.pop("status", None)
        res: Optional[dict[str, Any]] = None
        if patch_fields:
            res = ak.patch_card(task_id, patch_fields, actor="dashboard", client=cli)
        if archive_requested:
            cli.card_action(task_id, "archive", actor="dashboard")
            res = None
        if res is not None:
            patched_card = res.get("card")
            if isinstance(patched_card, Mapping) and patched_card:
                return {"task": ak.translate_card(patched_card, preview_chars=0), "source": "aurora"}
            if res.get("task") is not None:
                return {"task": res["task"], "source": "aurora"}
        card = (cli.get_card(task_id) or {}).get("card") or {}
        return {"task": ak.translate_card(card, preview_chars=0) if card else None, "source": "aurora"}

    return _call_write(f"update_task({task_id})", _run)


def try_delete_task(task_id: str) -> Optional[dict[str, Any]]:
    def _run(cli: ak.AuroraKanbanClient) -> dict[str, Any]:
        cli.card_action(task_id, "archive", actor="dashboard")
        return {"deleted": True, "task_id": task_id, "source": "aurora"}

    return _call_write(f"delete_task({task_id})", _run)


def try_add_comment(task_id: str, payload: Any) -> Optional[dict[str, Any]]:
    def _run(cli: ak.AuroraKanbanClient) -> dict[str, Any]:
        ak.post_card_comment(task_id, payload.body, author=payload.author or "dashboard", client=cli)
        return {"ok": True, "source": "aurora"}

    return _call_write(f"add_comment({task_id})", _run)


def try_add_link(payload: Any) -> Optional[dict[str, Any]]:
    def _run(cli: ak.AuroraKanbanClient) -> dict[str, Any]:
        res = ak.link_cards(payload.parent_id, payload.child_id, client=cli)
        return {"ok": True, "gated": (res.get("card") or {}).get("status") == "blocked", "source": "aurora"}

    return _call_write("add_link", _run)


def try_delete_link(parent_id: str, child_id: str) -> Optional[dict[str, Any]]:
    def _run(cli: ak.AuroraKanbanClient) -> dict[str, Any]:
        ak.unlink_cards(parent_id, child_id, client=cli)
        return {"ok": True, "source": "aurora"}

    return _call_write("delete_link", _run)


def _bulk_one(cli: ak.AuroraKanbanClient, tid: str, payload: Any) -> dict[str, Any]:
    entry: dict[str, Any] = {"id": tid, "ok": True}
    try:
        if payload.status == "running":
            return {"id": tid, "ok": False, "error": _RUNNING_DIRECT_MSG}
        if payload.status is not None and payload.status not in _ALLOWED_PATCH_STATUSES:
            return {"id": tid, "ok": False, "error": f"unknown status {payload.status!r}"}
        if payload.reclaim_first and payload.assignee is not None:
            cli.card_action(tid, "reclaim", actor="dashboard")
        patch_body: dict[str, Any] = {"actor": "dashboard"}
        if payload.status is not None and not payload.archive and payload.status != "archived":
            patch_body["status"] = payload.status
        if payload.assignee is not None:
            patch_body["assignee"] = payload.assignee
        if payload.priority is not None:
            patch_body["priority"] = int(payload.priority)
        if payload.result is not None:
            patch_body["result"] = payload.result
        if payload.metadata is not None:
            patch_body["metadata"] = payload.metadata
        if payload.clear_model_override:
            patch_body["model_override"] = ""
            patch_body["provider_override"] = ""
        elif payload.model_override is not None:
            patch_body["model_override"] = payload.model_override
            if payload.provider_override is not None:
                patch_body["provider_override"] = payload.provider_override
        if payload.clear_reasoning_effort:
            patch_body["reasoning_effort"] = ""
        elif payload.reasoning_effort is not None:
            patch_body["reasoning_effort"] = payload.reasoning_effort
        if len(patch_body) > 1:
            cli.update_card(tid, patch_body)
        if payload.archive or payload.status == "archived":
            cli.card_action(tid, "archive", actor="dashboard")
    except _AURORA_ERRORS as exc:
        entry.update(ok=False, error=str(exc))
    return entry


def try_bulk_update(payload: Any, ids: list[str]) -> Optional[dict[str, Any]]:
    def _run(cli: ak.AuroraKanbanClient) -> dict[str, Any]:
        return {"results": [_bulk_one(cli, tid, payload) for tid in ids], "source": "aurora"}

    return _call_write("bulk_update", _run)


def try_reclaim_task(task_id: str, payload: Any) -> Optional[dict[str, Any]]:
    def _run(cli: ak.AuroraKanbanClient) -> dict[str, Any]:
        cli.card_action(task_id, "reclaim", actor="dashboard", note=payload.reason)
        return {"ok": True, "task_id": task_id, "source": "aurora"}

    return _call_write(f"reclaim({task_id})", _run)


def try_reassign_task(task_id: str, payload: Any) -> Optional[dict[str, Any]]:
    def _run(cli: ak.AuroraKanbanClient) -> dict[str, Any]:
        if payload.reclaim_first:
            cli.card_action(task_id, "reclaim", actor="dashboard", note=payload.reason)
        cli.update_card(task_id, {"assignee": payload.profile or "", "actor": "dashboard"})
        return {"ok": True, "task_id": task_id, "assignee": payload.profile or None, "source": "aurora"}

    return _call_write(f"reassign({task_id})", _run)


def try_get_stats(board: Optional[str]) -> Optional[dict[str, Any]]:
    def _run(cli: ak.AuroraKanbanClient) -> dict[str, Any]:
        lane = _lane_filter(board)
        with poller_reads():
            open_cards = cli.list_cards(lane=lane, include_terminal=False, limit=500)
            done_cards = cli.list_cards(status="done", lane=lane, include_terminal=True, limit=500)
        now = int(time.time())
        by_status: dict[str, int] = {}
        by_assignee: dict[str, dict[str, int]] = {}
        oldest_ready_ts: Optional[int] = None
        for card in [*open_cards, *done_cards]:
            st = str(card.get("status") or "todo")
            if st in ("archived", "cancelled"):
                continue
            by_status[st] = by_status.get(st, 0) + 1
            assignee = card.get("assignee")
            if assignee:
                a_map = by_assignee.setdefault(str(assignee), {})
                a_map[st] = a_map.get(st, 0) + 1
            if st == "ready":
                ts = parse_iso_epoch_s(card.get("created_at"))
                if ts is not None and (oldest_ready_ts is None or ts < oldest_ready_ts):
                    oldest_ready_ts = ts
        return {
            "by_status": by_status,
            "by_assignee": by_assignee,
            "oldest_ready_age_seconds": max(0, now - oldest_ready_ts) if oldest_ready_ts is not None else None,
            "now": now,
            "source": "aurora",
        }

    if not is_enabled():
        return None
    cache_key = (str(get_hermes_home()), board or "default")
    return _AURORA_STATS_SWR_CACHE.get_or_compute(cache_key, lambda: _call("get_stats", _run))


def try_get_assignees(board: Optional[str]) -> Optional[dict[str, Any]]:
    def _run(cli: ak.AuroraKanbanClient) -> dict[str, Any]:
        lane = _lane_filter(board)
        with poller_reads():
            open_cards = cli.list_cards(lane=lane, include_terminal=False, limit=500)
        on_disk = set(kanban_db.list_profiles_on_disk())
        counts: dict[str, dict[str, int]] = {}
        for card in open_cards:
            assignee = card.get("assignee")
            st = str(card.get("status") or "todo")
            if assignee and st not in ("archived", "cancelled"):
                a_map = counts.setdefault(str(assignee), {})
                a_map[st] = a_map.get(st, 0) + 1
        return {
            "assignees": [
                {"name": name, "on_disk": name in on_disk, "counts": counts.get(name, {})}
                for name in sorted(on_disk | set(counts))
            ],
            "source": "aurora",
        }

    return _call("get_assignees", _run)


def try_list_active_workers(board: Optional[str]) -> Optional[dict[str, Any]]:
    def _run(cli: ak.AuroraKanbanClient) -> dict[str, Any]:
        lane = _lane_filter(board)
        with poller_reads():
            running = cli.list_cards(status="running", lane=lane, include_terminal=False, limit=200)
        workers = [
            {
                "run_id": c.get("current_run_id"),
                "task_id": c.get("id"),
                "task_title": c.get("title"),
                "task_status": "running",
                "task_assignee": c.get("assignee"),
                "profile": c.get("assignee") or "default",
                "worker_pid": None,
                "worker_id": c.get("lease_owner"),
                "started_at": parse_iso_epoch_s(c.get("current_run_started_at") or c.get("started_at")),
                "claim_lock": c.get("lease_owner"),
                "claim_expires": parse_iso_epoch_ms(c.get("lease_expires_at")),
                "last_heartbeat_at": parse_iso_epoch_s(c.get("last_heartbeat_at")),
                "max_runtime_seconds": c.get("max_runtime_seconds"),
            }
            for c in running
        ]
        return {"workers": workers, "count": len(workers), "checked_at": int(time.time()), "source": "aurora"}

    return _call("list_active_workers", _run)


def try_list_attachments(task_id: str) -> Optional[dict[str, Any]]:
    def _run(cli: ak.AuroraKanbanClient) -> dict[str, Any]:
        cli.get_card(task_id)
        return {"attachments": cli.list_attachments(task_id), "source": "aurora"}

    return _call(f"list_attachments({task_id})", _run)


def try_get_task_log(task_id: str) -> Optional[dict[str, Any]]:
    def _run(cli: ak.AuroraKanbanClient) -> dict[str, Any]:
        cli.get_card(task_id)
        return {
            "task_id": task_id,
            "path": "",
            "exists": False,
            "size_bytes": 0,
            "content": "",
            "truncated": False,
            "source": "aurora",
        }

    return _call(f"get_task_log({task_id})", _run)


def try_get_task_title_body(task_id: str) -> Optional[tuple[str, Optional[str]]]:
    def _run(cli: ak.AuroraKanbanClient) -> tuple[str, Optional[str]]:
        card = (cli.get_card(task_id) or {}).get("card") or {}
        return str(card.get("title") or ""), card.get("body")

    return _call(f"estimate_task({task_id})", _run)


def merge_governors_config(out: dict[str, Any]) -> None:
    if not is_enabled():
        return
    try:
        with poller_reads():
            out.update(ak.get_governors_config())
    except _AURORA_ERRORS as exc:
        log.warning("aurora_kanban get_config governors unavailable: %s", exc)


async def try_stream_events(ws: WebSocket) -> bool:
    """Keep ``/events`` WebSocket alive under Aurora without opening SQLite ``kanban.db``."""
    if not is_enabled():
        return False
    try:
        while True:
            try:
                msg = await asyncio.wait_for(ws.receive(), timeout=30.0)
                if msg["type"] == "websocket.disconnect":
                    return True
            except TimeoutError:
                pass
    except (WebSocketDisconnect, asyncio.CancelledError):
        return True
