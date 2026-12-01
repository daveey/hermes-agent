"""Aurora control-plane route dispatch helpers extracted from ``plugin_api.py``."""

from __future__ import annotations

import asyncio
import logging
from typing import Any, Callable, Optional

from fastapi import HTTPException, WebSocket, WebSocketDisconnect

log = logging.getLogger("plugins.kanban.dashboard.plugin_api")


def handle_error(aurora_kanban_mod: Any, op: str, exc: Exception) -> None:
    """When HERMES_AURORA_PRIMARY=1, fail explicitly instead of silently falling back to stale SQLite."""
    if aurora_kanban_mod.is_primary():
        status = getattr(exc, "status", None)
        if status == 404:
            raise HTTPException(status_code=404, detail=f"Card not found ({op})") from exc
        if isinstance(status, int) and 400 <= status < 500:
            raise HTTPException(status_code=status, detail=str(exc)) from exc
        log.error("aurora_kanban %s failed under HERMES_AURORA_PRIMARY=1 (no SQLite fallback): %s", op, exc)
        raise HTTPException(status_code=503, detail=f"Aurora kanban {op} unavailable: {exc}") from exc
    log.warning("aurora_kanban %s fallback to SQLite: %s", op, exc)


def _call(op: str, fn: Callable[[Any], Any], *, enabled_extra: bool = True) -> Any:
    from hermes_cli import aurora_kanban

    if not (enabled_extra and aurora_kanban.is_enabled()):
        return None
    try:
        return fn(aurora_kanban)
    except (
        aurora_kanban.AuroraKanbanError,
        OSError,
        ValueError,
        TypeError,
        KeyError,
        ImportError,
        RuntimeError,
    ) as exc:
        handle_error(aurora_kanban, op, exc)
        return None


def try_get_board(
    board: Optional[str],
    tenant: Optional[str],
    include_archived: bool,
    workflow_template_id: Optional[str],
    current_step_key: Optional[str],
    done_limit: int,
    default_board_fn: Callable[[], str],
) -> Optional[dict[str, Any]]:
    return _call(
        "get_board",
        lambda ak: ak.get_board(
            board=board or default_board_fn(),
            tenant=tenant,
            include_archived=bool(include_archived),
            done_limit=int(done_limit),
        ),
        enabled_extra=not workflow_template_id and not current_step_key,
    )


def try_get_task(task_id: str) -> Optional[dict[str, Any]]:
    return _call(f"get_task({task_id})", lambda ak: ak.get_card_detail(task_id))


def try_create_task(payload: Any, board: Optional[str]) -> Optional[dict[str, Any]]:
    def _run(ak: Any) -> dict[str, Any]:
        fields = payload.model_dump()
        res = ak.create_card_from_fields(
            title=payload.title,
            body=fields.get("body") or "",
            lane=(board or fields.get("tenant") or "default"),
            status=fields.get("status") or "ready",
            priority=int(fields.get("priority") or 0),
            created_by="dashboard",
            assignee=fields.get("assignee"),
            required_capabilities=fields.get("runs_on") or fields.get("requires") or [],
            skills=fields.get("skills") or [],
            model_override=fields.get("model_override"),
            provider_override=fields.get("provider_override"),
            reasoning_effort=fields.get("reasoning_effort"),
            workspace_kind=fields.get("workspace_kind") or "scratch",
            branch_name=fields.get("branch_name"),
            depends_on=list(fields.get("parents") or ()),
            idempotency_key=fields.get("idempotency_key"),
        )
        return {"task": res["task"], "source": "aurora"}

    return _call("create_task", _run)


def try_update_task(task_id: str, payload: Any) -> Optional[dict[str, Any]]:
    def _run(ak: Any) -> dict[str, Any]:
        fields = {k: v for k, v in payload.model_dump(exclude_unset=True).items() if v is not None}
        return ak.patch_card(task_id, fields, actor="dashboard")

    return _call(f"update_task({task_id})", _run)


def try_release_task(task_id: str, body: Any) -> Optional[dict[str, Any]]:
    def _run(ak: Any) -> dict[str, Any]:
        res = ak.perform_card_action(task_id, "release", actor="dashboard", note=body.note or body.reason)
        return {"ok": True, "source": "aurora", **res}

    return _call(f"release({task_id})", _run)


def try_delete_task(task_id: str) -> Optional[dict[str, Any]]:
    def _run(ak: Any) -> dict[str, Any]:
        ak.perform_card_action(task_id, "archive", actor="dashboard")
        return {"deleted": True, "task_id": task_id, "source": "aurora"}

    return _call(f"delete_task({task_id})", _run)


def try_add_comment(task_id: str, payload: Any) -> Optional[dict[str, Any]]:
    def _run(ak: Any) -> dict[str, Any]:
        ak.post_card_comment(task_id, payload.body, author=payload.author or "dashboard")
        return {"ok": True, "source": "aurora"}

    return _call(f"add_comment({task_id})", _run)


def try_add_link(payload: Any) -> Optional[dict[str, Any]]:
    def _run(ak: Any) -> dict[str, Any]:
        res = ak.link_cards(payload.parent_id, payload.child_id)
        return {"ok": True, "gated": (res.get("card") or {}).get("status") == "blocked", "source": "aurora"}

    return _call("add_link", _run)


def try_delete_link(parent_id: str, child_id: str) -> Optional[dict[str, Any]]:
    def _run(ak: Any) -> dict[str, Any]:
        ak.unlink_cards(parent_id, child_id)
        return {"ok": True, "source": "aurora"}

    return _call("delete_link", _run)


def try_bulk_update(payload: Any, ids: list[str], actor: str) -> Optional[dict[str, Any]]:
    def _run(ak: Any) -> dict[str, Any]:
        status = getattr(payload, "status", None)
        action = "archive" if status == "archived" else ("move" if status else "release")
        return ak.bulk_cards(action, ids, status=status, actor=actor or "dashboard")

    return _call("bulk_update", _run)


def try_reclaim_task(task_id: str, payload: Any) -> Optional[dict[str, Any]]:
    def _run(ak: Any) -> dict[str, Any]:
        ak.perform_card_action(task_id, "reclaim", actor="dashboard", note=payload.reason)
        return {"ok": True, "task_id": task_id, "source": "aurora"}

    return _call(f"reclaim({task_id})", _run)


def merge_governors_config(out: dict[str, Any]) -> None:
    from hermes_cli import aurora_kanban

    if not aurora_kanban.is_enabled():
        return
    try:
        out.update(aurora_kanban.get_governors_config())
    except (
        aurora_kanban.AuroraKanbanError,
        OSError,
        ValueError,
        TypeError,
        KeyError,
        ImportError,
        RuntimeError,
    ) as exc:
        log.warning("aurora_kanban get_config governors fallback: %s", exc)


def try_list_boards(default_board_fn: Callable[[], str]) -> Optional[dict[str, Any]]:
    return _call("get_boards", lambda ak: ak.get_boards(current=default_board_fn()))


async def try_stream_events(ws: WebSocket) -> bool:
    """Handle ``/events`` WebSocket under Aurora without opening legacy SQLite ``kanban.db``."""
    try:
        from hermes_cli import aurora_kanban as _ak

        aurora_on = bool(_ak.is_primary() or _ak.is_enabled())
    except (ImportError, AttributeError, OSError, RuntimeError):
        log.debug("aurora_kanban check failed in stream_events", exc_info=True)
        try:
            from hermes_cli.aurora_sessions import is_aurora_primary_enabled

            if is_aurora_primary_enabled():
                await ws.close()
                return True
        except ImportError:
            pass
        return False
    if not aurora_on:
        return False
    # Under Aurora primary/kanban, live board updates flow through Aurora SSE/polling;
    # never open legacy SQLite kanban.db via _EventTail.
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
