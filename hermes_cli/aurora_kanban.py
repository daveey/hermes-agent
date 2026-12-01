"""Stage B Aurora Kanban & Workers control-plane adapter.

Translates ``hermes-control-plane`` HTTP API responses (``/v1/cards``, ``/v1/lanes``,
``/v1/workers``, ``/v1/cards/{id}/{action}``) into the exact JSON shapes expected by:
  - Desktop Kanban boards switcher (``GET /api/plugins/kanban/boards``)
  - Desktop Kanban board view (``GET /api/plugins/kanban/board``)
  - Runners Workers panel (``GET /api/plugins/runners/v1/fleet``)

Also provides Tailscale worker-daemon configuration helpers (``http://100.104.201.88:8780``
with ``HERMES_CP_API_TOKEN``) and feature-flag helpers (``HERMES_AURORA_KANBAN=1``,
``HERMES_AURORA_CP_URL=http://127.0.0.1:8780``).

Pure stdlib only so it can be imported from ``hermes-agent``, ``plugins/runners``,
or standalone worker tooling without pulling in extra runtime dependencies.
"""
from __future__ import annotations

from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import socket
import time
from typing import Any, Mapping
import urllib.error
import urllib.parse
import urllib.request

DEFAULT_CP_URL = "http://127.0.0.1:8780"
TAILSCALE_CP_URL = "http://100.104.201.88:8780"

# Exact left-to-right column order matching ``hermes_cli.kanban_workflow.DEFAULT_WORKFLOW``.
BOARD_COLUMNS: tuple[str, ...] = (
    "triage",
    "todo",
    "scheduled",
    "ready",
    "running",
    "blocked",
    "review",
    "done",
)
VALID_CARD_ACTIONS: frozenset[str] = frozenset({
    "release",
    "reclaim",
    "unblock",
    "retry",
    "approve",
    "archive",
    "cancel",
})
TERMINAL_STATUSES: frozenset[str] = frozenset({"done", "archived", "cancelled"})
UNSEEN_MS = 10 * 60 * 1000
METRICS_STALE_MS = 2 * 60 * 1000
_CARD_SUMMARY_PREVIEW_CHARS = 200


class AuroraKanbanError(RuntimeError):
    """Raised when a control-plane HTTP call fails or returns an invalid payload."""

    def __init__(self, status: int | None, message: str, *, detail: Any = None) -> None:
        super().__init__(message)
        self.status = status
        self.detail = detail


_ENV_FILE_CACHE: dict[str, tuple[int, dict[str, str]]] = {}


def _load_aurora_env_file() -> dict[str, str]:
    """Read ``<HERMES_HOME>/aurora-cp.env`` if present (cached by mtime)."""
    hermes_home = os.environ.get("HERMES_HOME") or str(Path.home() / ".hermes")
    env_path = Path(hermes_home) / "aurora-cp.env"
    key = str(env_path)
    try:
        st = env_path.stat()
    except OSError:
        _ENV_FILE_CACHE.pop(key, None)
        return {}
    cached = _ENV_FILE_CACHE.get(key)
    if cached is not None and cached[0] == st.st_mtime_ns:
        return cached[1]
    parsed: dict[str, str] = {}
    try:
        for raw_line in env_path.read_text(encoding="utf-8").splitlines():
            line = raw_line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            k = k.strip()
            v = v.strip().strip("'\"")
            if k:
                parsed[k] = v
    except OSError:
        return {}
    _ENV_FILE_CACHE[key] = (st.st_mtime_ns, parsed)
    return parsed


def _env_lookup(keys: tuple[str, ...], env: Mapping[str, str] | None = None) -> str:
    src = os.environ if env is None else env
    for k in keys:
        val = src.get(k)
        if val is not None and str(val).strip() != "":
            return str(val).strip()
    if env is None:
        file_env = _load_aurora_env_file()
        for k in keys:
            val = file_env.get(k)
            if val is not None and str(val).strip() != "":
                return str(val).strip()
    return ""


def is_enabled(env: Mapping[str, str] | None = None) -> bool:
    """Return True when Aurora control-plane adapter is enabled via env or ``aurora-cp.env``."""
    src = os.environ if env is None else env
    explicit = src.get("HERMES_AURORA_KANBAN")
    if explicit is not None and str(explicit).strip() != "":
        return str(explicit).strip().lower() in ("1", "true", "yes", "on")
    if env is not None:
        return False
    file_env = _load_aurora_env_file()
    raw = str(file_env.get("HERMES_AURORA_KANBAN") or "").strip().lower()
    if raw:
        return raw in ("1", "true", "yes", "on")
    # If aurora-cp.env is present with a control-plane token (hub/worker), default to Aurora on.
    return bool(
        file_env.get("HERMES_CONTROL_PLANE_TOKEN")
        or file_env.get("HERMES_CP_API_TOKEN")
        or file_env.get("HERMES_AURORA_CP_TOKEN")
    )


def control_plane_url(env: Mapping[str, str] | None = None) -> str:
    """Resolve the Aurora control-plane base URL (default ``http://127.0.0.1:8780``)."""
    url = _env_lookup(("HERMES_AURORA_CP_URL", "HERMES_CONTROL_PLANE_URL"), env) or DEFAULT_CP_URL
    return url.rstrip("/")


def control_plane_token(env: Mapping[str, str] | None = None) -> str | None:
    """Resolve the optional Bearer API token for Aurora control-plane calls."""
    tok = _env_lookup(("HERMES_CP_API_TOKEN", "HERMES_AURORA_CP_TOKEN", "HERMES_CONTROL_PLANE_TOKEN"), env)
    return tok or None


def worker_daemon_env(
    *,
    cp_url: str | None = None,
    api_token: str | None = None,
    max_slots: int | None = None,
    host_type: str = "ec2",
    capabilities: tuple[str, ...] | list[str] | None = None,
    evidence_root: str | None = "/home/ubuntu/.hermes/kanban/evidence",
    env: Mapping[str, str] | None = None,
) -> dict[str, str]:
    """Build environment variables for ``hermes-worker-daemon`` pulling over Tailscale."""
    src = os.environ if env is None else env
    resolved_url = (cp_url or src.get("HERMES_AURORA_CP_URL") or TAILSCALE_CP_URL).strip().rstrip("/")
    resolved_token = api_token if api_token is not None else control_plane_token(src)
    out: dict[str, str] = {
        "HERMES_CONTROL_PLANE_URL": resolved_url,
        "HERMES_AURORA_CP_URL": resolved_url,
        "HERMES_WORKER_HOST_TYPE": host_type,
        "HERMES_WORKER_WORK_ROOT": "/tmp/hermes-work",
        "HERMES_WORKER_MIRROR_ROOT": "/var/cache/hermes-mirrors",
    }
    if resolved_token:
        out["HERMES_CP_API_TOKEN"] = resolved_token
        out["HERMES_CONTROL_PLANE_TOKEN"] = resolved_token
    if max_slots is not None:
        out["HERMES_WORKER_MAX_SLOTS"] = str(int(max_slots))
    elif host_type == "ec2":
        out["HERMES_WORKER_MAX_SLOTS"] = str(max(1, min(os.cpu_count() or 16, 32)))
    if capabilities:
        out["HERMES_WORKER_CAPABILITIES"] = ",".join(str(c).strip() for c in capabilities if str(c).strip())
    if evidence_root:
        out["HERMES_WORKER_EVIDENCE_ROOT"] = str(evidence_root)
    return out


class AuroraKanbanClient:
    """Thread-safe HTTP client for ``hermes-control-plane`` ``/v1/*`` Kanban & Workers endpoints."""

    def __init__(
        self,
        base_url: str | None = None,
        *,
        api_token: str | None = None,
        timeout_s: float = 10.0,
        env: Mapping[str, str] | None = None,
    ) -> None:
        self.base_url = (base_url or control_plane_url(env)).rstrip("/")
        self.api_token = api_token if api_token is not None else control_plane_token(env)
        self.timeout_s = float(timeout_s)

    def _request(
        self,
        method: str,
        path: str,
        *,
        query: Mapping[str, Any] | None = None,
        body: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        url = f"{self.base_url}{path}"
        if query:
            params = {k: str(v).lower() if isinstance(v, bool) else str(v)
                      for k, v in query.items() if v is not None}
            if params:
                url = f"{url}?{urllib.parse.urlencode(params)}"
        data = None if body is None else json.dumps(body).encode("utf-8")
        headers = {"Accept": "application/json"}
        if data is not None:
            headers["Content-Type"] = "application/json"
        if self.api_token:
            headers["Authorization"] = f"Bearer {self.api_token}"
        req = urllib.request.Request(url, data=data, method=method, headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=self.timeout_s) as resp:
                raw = resp.read()
                if not raw:
                    return {}
                parsed = json.loads(raw.decode("utf-8"))
                return parsed if isinstance(parsed, dict) else {"data": parsed}
        except urllib.error.HTTPError as exc:
            raw_err = exc.read().decode("utf-8", errors="replace") if exc.fp else str(exc.reason)
            detail: Any = raw_err
            try:
                detail = json.loads(raw_err)
            except ValueError:
                pass
            raise AuroraKanbanError(exc.code, f"HTTP {exc.code} {method} {path}: {raw_err}", detail=detail) from exc
        except (urllib.error.URLError, TimeoutError, OSError, json.JSONDecodeError) as exc:
            raise AuroraKanbanError(None, f"Request failed {method} {path}: {exc}") from exc

    def health(self) -> dict[str, Any]:
        return self._request("GET", "/healthz")

    def ready(self) -> dict[str, Any]:
        return self._request("GET", "/readyz")

    def metrics(self) -> dict[str, Any]:
        return self._request("GET", "/v1/metrics")

    def list_cards(
        self,
        *,
        status: str | None = None,
        lane: str | None = None,
        owning_session_id: str | None = None,
        include_terminal: bool = False,
        limit: int = 500,
    ) -> list[dict[str, Any]]:
        payload = self._request(
            "GET",
            "/v1/cards",
            query={
                "status": status,
                "lane": lane,
                "owning_session_id": owning_session_id,
                "include_terminal": include_terminal,
                "limit": max(1, min(int(limit), 500)),
            },
        )
        cards = payload.get("cards")
        return list(cards) if isinstance(cards, list) else []

    def get_card(self, card_id: str) -> dict[str, Any]:
        return self._request("GET", f"/v1/cards/{urllib.parse.quote(card_id, safe='')}")

    def create_card(self, payload: Mapping[str, Any]) -> dict[str, Any]:
        return self._request("POST", "/v1/cards", body=payload)

    def update_card(self, card_id: str, payload: Mapping[str, Any]) -> dict[str, Any]:
        return self._request("PATCH", f"/v1/cards/{urllib.parse.quote(card_id, safe='')}", body=payload)

    def add_dependency(self, parent_id: str, child_id: str) -> dict[str, Any]:
        return self._request(
            "POST",
            f"/v1/cards/{urllib.parse.quote(parent_id, safe='')}/dependencies",
            body={"child_id": child_id},
        )

    def remove_dependency(self, parent_id: str, child_id: str) -> dict[str, Any]:
        return self._request(
            "DELETE",
            f"/v1/cards/{urllib.parse.quote(parent_id, safe='')}/dependencies/{urllib.parse.quote(child_id, safe='')}",
        )

    def card_action(
        self,
        card_id: str,
        action: str,
        *,
        actor: str = "user",
        note: str | None = None,
    ) -> dict[str, Any]:
        if action not in VALID_CARD_ACTIONS:
            raise ValueError(f"unsupported card action {action!r}; expected one of {sorted(VALID_CARD_ACTIONS)}")
        body: dict[str, Any] = {"actor": actor}
        if note is not None:
            body["note"] = note
        return self._request(
            "POST",
            f"/v1/cards/{urllib.parse.quote(card_id, safe='')}/{action}",
            body=body,
        )

    def add_comment(self, card_id: str, body: str, *, author: str = "user") -> dict[str, Any]:
        return self._request(
            "POST",
            f"/v1/cards/{urllib.parse.quote(card_id, safe='')}/comments",
            body={"author": author, "body": body},
        )

    def list_lanes(self) -> list[dict[str, Any]]:
        payload = self._request("GET", "/v1/lanes")
        lanes = payload.get("lanes")
        return list(lanes) if isinstance(lanes, list) else []

    def upsert_lane(self, lane_name: str, payload: Mapping[str, Any]) -> dict[str, Any]:
        return self._request("PUT", f"/v1/lanes/{urllib.parse.quote(lane_name, safe='')}", body=payload)

    def list_workers(self) -> list[dict[str, Any]]:
        payload = self._request("GET", "/v1/workers")
        workers = payload.get("workers")
        return list(workers) if isinstance(workers, list) else []

    def heartbeat_worker(self, payload: Mapping[str, Any]) -> dict[str, Any]:
        return self._request("POST", "/v1/workers/heartbeat", body=payload)

    def claim_leases(self, payload: Mapping[str, Any]) -> list[dict[str, Any]]:
        payload_out = self._request("POST", "/v1/leases/claim", body=payload)
        leases = payload_out.get("leases")
        return list(leases) if isinstance(leases, list) else []


# --- Timestamp & field translation helpers -----------------------------------

def _parse_iso_epoch_s(value: Any) -> int | None:
    if value is None or value == "":
        return None
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return int(value / 1000) if value > 10_000_000_000 else int(value)
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        try:
            dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            return int(dt.timestamp())
        except ValueError:
            return None
    return None


def _parse_iso_epoch_ms(value: Any) -> int | None:
    if value is None or value == "":
        return None
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return int(value) if value > 10_000_000_000 else int(value * 1000)
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        try:
            dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            return int(dt.timestamp() * 1000)
        except ValueError:
            return None
    return None


def _card_age(created_s: int | None, started_s: int | None, completed_s: int | None, now_s: int) -> dict[str, int | None]:
    return {
        "created_age_seconds": max(0, now_s - created_s) if created_s is not None else None,
        "started_age_seconds": max(0, now_s - started_s) if started_s is not None else None,
        "time_to_complete_seconds": (
            max(0, completed_s - started_s)
            if completed_s is not None and started_s is not None
            else None
        ),
    }


def translate_card(
    card: Mapping[str, Any],
    *,
    now_s: int | None = None,
    preview_chars: int = _CARD_SUMMARY_PREVIEW_CHARS,
) -> dict[str, Any]:
    """Translate one Aurora ``/v1/cards`` record into the Desktop Kanban board card shape."""
    now = int(time.time()) if now_s is None else int(now_s)
    created_s = _parse_iso_epoch_s(card.get("created_at"))
    started_s = _parse_iso_epoch_s(card.get("started_at"))
    completed_s = _parse_iso_epoch_s(card.get("completed_at"))
    lease_expires_ms = _parse_iso_epoch_ms(card.get("lease_expires_at"))
    body_full = str(card.get("body") or "")
    body_truncated = False
    body_out = body_full
    if preview_chars > 0 and len(body_full) > preview_chars:
        body_out = body_full[:preview_chars]
        body_truncated = True

    meta = card.get("metadata") if isinstance(card.get("metadata"), dict) else {}
    lane = str(card.get("lane") or "default")
    tenant = card.get("tenant") or lane
    caps = list(card.get("required_capabilities") or ())
    blocking_q = card.get("blocking_question")
    blocking_choices = card.get("blocking_choices")
    human_request = None
    if blocking_q or card.get("red"):
        human_request = {
            "question": blocking_q or card.get("last_error") or f"Card {card.get('id')} needs input",
            "choices": list(blocking_choices or ()),
            "kind": card.get("block_kind") or "human",
        }

    result_text = card.get("result")
    latest_summary = (
        str(result_text)[:preview_chars]
        if isinstance(result_text, str) and result_text
        else (str(card.get("last_error"))[:preview_chars] if card.get("last_error") else None)
    )
    unmet_deps = int(card.get("unmet_dependencies") or 0)
    owning_sid = card.get("owning_session_id") or None

    translated: dict[str, Any] = {
        "id": str(card["id"]),
        "title": str(card.get("title") or ""),
        "body": body_out,
        "status": str(card.get("status") or "todo"),
        "priority": int(card.get("priority") or 0),
        "assignee": card.get("assignee") or None,
        "lane": lane,
        "tenant": tenant,
        "project_id": card.get("project_id") or None,
        "created_by": card.get("created_by") or "user",
        "human_approved": bool(card.get("human_approved", True)),
        "created_at": created_s,
        "started_at": started_s,
        "completed_at": completed_s,
        "updated_at": _parse_iso_epoch_s(card.get("updated_at")),
        "workspace_kind": card.get("workspace_kind") or "scratch",
        "branch_name": card.get("branch_name") or None,
        "skills": list(card.get("skills") or ()),
        "runs_on": caps,
        "requires": caps,
        "required_capabilities": caps,
        "model_tier": card.get("model_tier") or None,
        "model_override": card.get("model_override") or None,
        "provider_override": card.get("provider_override") or None,
        "reasoning_effort": card.get("reasoning_effort") or None,
        "max_runtime_seconds": int(card.get("max_runtime_seconds") or 2700),
        "max_retries": int(card.get("max_retries") or 2),
        "consecutive_failures": int(card.get("consecutive_failures") or 0),
        "last_failure_error": card.get("last_error") or None,
        "result": result_text,
        "session_id": owning_sid,
        "managing_session_id": owning_sid,
        "block_kind": card.get("block_kind") or None,
        "human_request": human_request,
        "red": bool(card.get("red", False)),
        "lease_holder": card.get("lease_owner") or None,
        "lease_expires": lease_expires_ms,
        "claim_expires": lease_expires_ms,
        "current_run_id": card.get("current_run_id") or None,
        "current_run_started_at": started_s if card.get("status") == "running" else None,
        "latest_summary": latest_summary,
        "link_counts": {"parents": unmet_deps, "children": 0},
        "unmet_dependencies": unmet_deps,
        "comment_count": int(meta.get("comment_count") or 0),
        "progress": None,
        "age": _card_age(created_s, started_s, completed_s, now),
        "diagnostics": [],
        "available_actions": list(card.get("available_actions") or ()),
        "metadata": meta,
    }
    if body_truncated:
        translated["body_truncated"] = True
    return translated


def _empty_counts() -> dict[str, int]:
    return {col: 0 for col in (*BOARD_COLUMNS, "archived")}


def translate_boards(
    lanes: list[Mapping[str, Any]],
    cards: list[Mapping[str, Any]],
    *,
    current: str = "default",
) -> dict[str, Any]:
    """Translate Aurora ``/v1/lanes`` + ``/v1/cards`` into ``GET /api/plugins/kanban/boards``."""
    by_lane_counts: dict[str, dict[str, int]] = {}
    all_counts = _empty_counts()
    for card in cards:
        status = str(card.get("status") or "todo")
        bucket = status if status in all_counts else ("archived" if status == "cancelled" else "todo")
        all_counts[bucket] += 1
        lane_name = str(card.get("lane") or "default")
        lane_counts = by_lane_counts.setdefault(lane_name, _empty_counts())
        lane_counts[bucket] += 1

    lane_meta_by_name = {str(l["name"]): l for l in lanes if l.get("name")}
    slugs: list[str] = ["default"]
    for name in sorted(set(lane_meta_by_name) | set(by_lane_counts)):
        if name != "default":
            slugs.append(name)

    boards_out: list[dict[str, Any]] = []
    for slug in slugs:
        meta = lane_meta_by_name.get(slug, {})
        counts = dict(all_counts if slug == "default" else by_lane_counts.get(slug, _empty_counts()))
        # If no card list was provided for a lane, fall back to the lane's aggregate counts.
        if not cards and meta:
            counts["running"] = int(meta.get("running") or 0)
            counts["ready"] = int(meta.get("ready") or 0)
            counts["blocked"] = int(meta.get("blocked") or 0)
        total = sum(n for st, n in counts.items() if st != "archived")
        boards_out.append({
            "slug": slug,
            "name": "Default" if slug == "default" else slug,
            "description": f"Aurora lane {slug}" if slug != "default" else "All Aurora control-plane cards",
            "is_current": slug == current,
            "counts": counts,
            "total": total,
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
    return {"boards": boards_out, "current": current}


def translate_board(
    cards: list[Mapping[str, Any]],
    lanes: list[Mapping[str, Any]] | None = None,
    *,
    board: str = "default",
    tenant: str | None = None,
    include_archived: bool = False,
    done_limit: int = 80,
    now_s: int | None = None,
    latest_event_id: int = 0,
) -> dict[str, Any]:
    """Translate Aurora ``/v1/cards`` into the exact ``GET /api/plugins/kanban/board`` payload."""
    now = int(time.time()) if now_s is None else int(now_s)
    columns: dict[str, list[dict[str, Any]]] = {col: [] for col in BOARD_COLUMNS}
    if include_archived:
        columns["archived"] = []

    tenants_set: set[str] = set()
    assignees_set: set[str] = set()
    board_norm = (board or "default").strip()

    for raw in cards:
        raw_lane = str(raw.get("lane") or "default")
        if board_norm != "default" and raw_lane != board_norm:
            continue
        raw_tenant = raw.get("tenant") or raw_lane
        if tenant and raw_tenant != tenant:
            continue
        status = str(raw.get("status") or "todo")
        if status in ("archived", "cancelled"):
            if not include_archived:
                continue
            bucket = "archived"
        else:
            bucket = status if status in columns else "todo"

        item = translate_card(raw, now_s=now)
        columns[bucket].append(item)
        if item.get("tenant"):
            tenants_set.add(str(item["tenant"]))
        if item.get("assignee"):
            assignees_set.add(str(item["assignee"]))

    # Match board_read.py done ordering: completed_at DESC NULLS LAST, id DESC.
    columns["done"].sort(key=lambda d: d["id"], reverse=True)
    columns["done"].sort(key=lambda d: (d["completed_at"] is None, -(d["completed_at"] or 0)))
    done_total = len(columns["done"])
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
        "latest_event_id": int(latest_event_id),
        "now": now,
        "source": "aurora",
    }
    if lanes is not None:
        out["lanes"] = list(lanes)
    return out


def _worker_load(metadata: Mapping[str, Any], now_ms: int) -> dict[str, Any] | None:
    metrics = metadata.get("metrics") if isinstance(metadata, Mapping) else None
    if not isinstance(metrics, Mapping):
        return None
    at_ms = _parse_iso_epoch_ms(metrics.get("at"))
    if at_ms is None:
        return None
    keys = ("cpu_load1", "cpus", "mem_used_pct", "disk_free_gb", "disk_total_gb")
    out: dict[str, Any] = {k: metrics[k] for k in keys if isinstance(metrics.get(k), (int, float))}
    out["at"] = at_ms
    out["stale"] = (now_ms - at_ms) > METRICS_STALE_MS
    return out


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

    running_by_worker: dict[str, list[dict[str, Any]]] = {}
    waiting_cards: list[Mapping[str, Any]] = []
    parked_cards: list[dict[str, Any]] = []
    held_cards: list[dict[str, Any]] = []

    for card in cards:
        cid = str(card.get("id") or "")
        status = str(card.get("status") or "")
        lane = str(card.get("lane") or "default")
        lease_owner = card.get("lease_owner") or None
        lease_exp_ms = _parse_iso_epoch_ms(card.get("lease_expires_at"))
        lease_live = bool(lease_owner) and (lease_exp_ms is None or lease_exp_ms > now)

        if status == "running" or lease_live:
            holder = str(lease_owner or "unassigned")
            running_by_worker.setdefault(holder, []).append({
                "board": lane,
                "task": cid,
                "title": str(card.get("title") or ""),
                "started_at": _parse_iso_epoch_s(card.get("started_at")),
            })
            continue

        if status in TERMINAL_STATUSES or status in ("blocked", "triage", "todo", "review"):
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

        unmet = int(card.get("unmet_dependencies") or 0)
        if unmet > 0:
            parked_cards.append({
                "board": lane,
                "task": cid,
                "title": str(card.get("title") or ""),
                "status": "ready",
                "label": "parked",
                "wait": "dependency_wait",
                "unmet_dependencies": unmet,
            })
            continue

        if lane in paused_lanes:
            held_cards.append({
                "board": lane,
                "task": cid,
                "title": str(card.get("title") or ""),
                "status": "ready",
                "hold_reason": "lane_paused",
                "lane": lane,
            })
            continue

        if (lane in approval_lanes or lane == "hermes") and not bool(card.get("human_approved", True)):
            held_cards.append({
                "board": lane,
                "task": cid,
                "title": str(card.get("title") or ""),
                "status": "ready",
                "hold_reason": "awaiting_approval",
                "lane": lane,
            })
            continue

        meta = card.get("metadata") if isinstance(card.get("metadata"), dict) else {}
        if meta.get("hold_reason"):
            held_cards.append({
                "board": lane,
                "task": cid,
                "title": str(card.get("title") or ""),
                "status": "ready",
                "hold_reason": str(meta["hold_reason"]),
                "lane": lane,
            })
            continue

        waiting_cards.append(card)

    by_id = {str(w["worker_id"]): w for w in workers if w.get("worker_id")}
    rows: list[dict[str, Any]] = []
    for name in sorted(set(by_id) | set(running_by_worker)):
        w = by_id.get(name)
        running = running_by_worker.get(name, [])
        running.sort(key=lambda r: (r["started_at"] is None, r["started_at"] or 0, r["task"]))
        meta = (w.get("metadata") if isinstance(w, Mapping) and isinstance(w.get("metadata"), dict) else {})
        seen_ms = _parse_iso_epoch_ms(w.get("last_seen_at")) if w else None
        raw_status = str(w.get("status") or "online") if w else "unknown"
        caps = list(w.get("capabilities") or ()) if w else []
        cap_set = set(caps)
        slots = int(w["max_slots"]) if w and isinstance(w.get("max_slots"), int) else None

        if w is None:
            state, reason = "unknown", "not registered in Aurora control plane"
        elif raw_status == "draining":
            if seen_ms is not None and (now - seen_ms) > UNSEEN_MS and not running:
                state, reason = "stopped", f"stopped: draining, not seen for {int((now - seen_ms) / 60000)} min"
            else:
                state, reason = "draining", "draining"
        elif raw_status in ("offline", "stopped"):
            state, reason = ("lost" if running else "stopped"), f"worker {raw_status}"
        elif seen_ms is None:
            state, reason = "unknown", "never seen by Aurora control plane"
        elif (now - seen_ms) > UNSEEN_MS:
            state = "lost" if running else "asleep"
            reason = f"not seen for {int((now - seen_ms) / 60000)} min"
        else:
            state, reason = "active", None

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

        rows.append({
            "name": name,
            "me": bool(me and name == me),
            "state": state,
            "reason": reason,
            "last_seen": seen_ms,
            "hold_reason": (meta.get("hold_reason") or None) if held_machine else None,
            "hold_by": (meta.get("hold_by") or None) if held_machine else None,
            "hold_owner": (meta.get("hold_owner") or None) if held_machine else None,
            "hold_at": _parse_iso_epoch_ms(meta.get("hold_at")) if held_machine else None,
            "labels": caps,
            "pinned_only": bool(meta.get("pinned_only", False)),
            "slots": slots,
            "slots_source": "aurora" if slots is not None else None,
            "waiting": fit if w is not None else None,
            "ineligible": (len(waiting_cards) - fit) if w is not None else None,
            "ineligible_pool_worker": ineligible_pool_worker if w is not None else None,
            "ineligible_note": ineligible_note,
            "load": _worker_load(meta, now),
            "running": running,
            "host_type": w.get("host_type") if w else None,
            "instance_id": w.get("instance_id") if w else None,
        })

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
    now_dt = datetime.fromtimestamp((now_ms / 1000.0) if now_ms is not None else time.time(), tz=timezone.utc)
    return {
        "contract_version": 1,
        "profile": profile,
        "generated_at": now_dt.isoformat().replace("+00:00", "Z"),
        "gateways": translate_fleet_gateways(workers, cards, lanes, now_ms=now_ms, me=me),
        "ci": ci if ci is not None else {"state": "not_configured", "machines": []},
    }


# --- High-level Stage B facade helpers ---------------------------------------

def get_boards(
    client: AuroraKanbanClient | None = None,
    *,
    current: str = "default",
) -> dict[str, Any]:
    cli = client or AuroraKanbanClient()
    lanes = cli.list_lanes()
    cards = cli.list_cards(include_terminal=True, limit=500)
    return translate_boards(lanes, cards, current=current)


def get_board(
    client: AuroraKanbanClient | None = None,
    *,
    board: str = "default",
    tenant: str | None = None,
    include_archived: bool = False,
    done_limit: int = 80,
) -> dict[str, Any]:
    cli = client or AuroraKanbanClient()
    cards = cli.list_cards(
        lane=None if (not board or board == "default") else board,
        include_terminal=True,
        limit=500,
    )
    lanes = cli.list_lanes()
    return translate_board(
        cards,
        lanes,
        board=board or "default",
        tenant=tenant,
        include_archived=include_archived,
        done_limit=done_limit,
    )


def perform_card_action(
    card_id: str,
    action: str,
    *,
    actor: str = "user",
    note: str | None = None,
    client: AuroraKanbanClient | None = None,
) -> dict[str, Any]:
    cli = client or AuroraKanbanClient()
    return cli.card_action(card_id, action, actor=actor, note=note)


def build_fleet_gateway_section(
    client: AuroraKanbanClient | None = None,
    *,
    me: str | None = None,
) -> dict[str, Any]:
    cli = client or AuroraKanbanClient()
    workers = cli.list_workers()
    cards = cli.list_cards(include_terminal=False, limit=500)
    lanes = cli.list_lanes()
    return translate_fleet_gateways(
        workers,
        cards,
        lanes,
        me=me or (socket.gethostname() or None),
    )


def get_card_detail(
    card_id: str,
    client: AuroraKanbanClient | None = None,
) -> dict[str, Any]:
    """Translate ``GET /v1/cards/{id}`` into Desktop ``GET /api/plugins/kanban/tasks/{id}`` shape."""
    cli = client or AuroraKanbanClient()
    raw = cli.get_card(card_id)
    card = raw.get("card") or {}
    runs_raw = raw.get("runs") or []
    comments_raw = raw.get("comments") or []
    deps = list(raw.get("dependencies") or ())
    task_d = translate_card(card)
    runs_out = [
        {
            "id": str(r.get("id") or ""),
            "task_id": card_id,
            "worker_id": r.get("worker_id"),
            "status": r.get("status"),
            "outcome": r.get("outcome"),
            "model_used": r.get("model_used"),
            "provider_used": r.get("provider_used"),
            "summary": r.get("summary"),
            "error": r.get("error"),
            "started_at": _parse_iso_epoch_s(r.get("started_at")),
            "ended_at": _parse_iso_epoch_s(r.get("ended_at")),
            "last_heartbeat_at": _parse_iso_epoch_s(r.get("last_heartbeat_at")),
        }
        for r in runs_raw
    ]
    comments_out = [
        {
            "id": c.get("id"),
            "task_id": card_id,
            "author": c.get("author") or "user",
            "body": c.get("body") or "",
            "created_at": _parse_iso_epoch_s(c.get("created_at")),
        }
        for c in comments_raw
    ]
    return {
        "task": task_d,
        "runs": runs_out,
        "comments": comments_out,
        "events": [],
        "parents": [{"id": d} for d in deps],
        "children": [],
        "attachments": [],
        "source": "aurora",
    }


def _resolve_create_owning_session(
    explicit_sid: Any,
    *,
    default_tid: str = "",
    src_env: Mapping[str, str] | None = None,
    client: AuroraKanbanClient | None = None,
) -> str | None:
    """Resolve an owning session for a newly created card.

    Order:
      1. Explicit ``session_id`` argument.
      2. Active parent card's ``owning_session_id`` (when a worker spawns a child/continuation).
      3. Request-scoped ``HERMES_SESSION_ID`` (context var, then env).
    Server-side ``POST /v1/cards`` inherits from ``depends_on`` or falls back to
    ``kanban_owner_needs_you`` if this returns ``None``.
    """
    if isinstance(explicit_sid, str) and explicit_sid.strip():
        return explicit_sid.strip()
    if default_tid and client is not None:
        try:
            parent_card = client.get_card(default_tid)
            parent_sid = parent_card.get("owning_session_id")
            if isinstance(parent_sid, str) and parent_sid.strip():
                return parent_sid.strip()
        except Exception:
            pass
    try:
        from gateway.session_context import get_session_env

        ctx_sid = get_session_env("HERMES_SESSION_ID", "")
        if isinstance(ctx_sid, str) and ctx_sid.strip():
            return ctx_sid.strip()
    except Exception:
        pass
    env = os.environ if src_env is None else src_env
    env_sid = str(env.get("HERMES_SESSION_ID") or "").strip()
    return env_sid or None


def create_card_from_fields(
    *,
    title: str,
    body: str = "",
    lane: str = "default",
    status: str = "ready",
    priority: int = 0,
    created_by: str = "user",
    assignee: str | None = None,
    required_capabilities: list[str] | tuple[str, ...] | None = None,
    skills: list[str] | tuple[str, ...] | None = None,
    model_override: str | None = None,
    provider_override: str | None = None,
    reasoning_effort: str | None = None,
    workspace_kind: str = "scratch",
    branch_name: str | None = None,
    owning_session_id: str | None = None,
    depends_on: list[str] | None = None,
    idempotency_key: str | None = None,
    metadata: dict[str, Any] | None = None,
    client: AuroraKanbanClient | None = None,
) -> dict[str, Any]:
    """Create a live Aurora-native card via ``POST /v1/cards`` and return Desktop-translated ``task``."""
    cli = client or AuroraKanbanClient()
    meta = dict(metadata or {})
    meta.setdefault("aurora_native", True)
    payload: dict[str, Any] = {
        "title": title.strip(),
        "body": body or "",
        "lane": (lane or "default").strip() or "default",
        "status": status or "ready",
        "priority": int(priority or 0),
        "created_by": created_by or "user",
        "human_approved": True,
        "assignee": assignee,
        "required_capabilities": list(required_capabilities or ()),
        "skills": list(skills or ()),
        "model_override": model_override,
        "provider_override": provider_override,
        "reasoning_effort": reasoning_effort,
        "workspace_kind": workspace_kind or "scratch",
        "branch_name": branch_name,
        "owning_session_id": owning_session_id,
        "depends_on": list(depends_on or ()),
        "idempotency_key": idempotency_key,
        "metadata": meta,
    }
    resp = cli.create_card(payload)
    card = resp.get("card") or {}
    return {
        "created": bool(resp.get("created", True)),
        "source": "aurora",
        "card": card,
        "task": translate_card(card) if card else None,
    }


def post_card_comment(
    card_id: str,
    body: str,
    *,
    author: str = "user",
    client: AuroraKanbanClient | None = None,
) -> dict[str, Any]:
    cli = client or AuroraKanbanClient()
    resp = cli.add_comment(card_id, body, author=author)
    c = resp.get("comment") or {}
    return {
        "source": "aurora",
        "comment": {
            "id": c.get("id"),
            "task_id": card_id,
            "author": c.get("author") or author,
            "body": c.get("body") or body,
            "created_at": _parse_iso_epoch_s(c.get("created_at")),
        },
    }


def patch_card(
    card_id: str,
    fields: Mapping[str, Any],
    *,
    actor: str = "user",
    client: AuroraKanbanClient | None = None,
) -> dict[str, Any]:
    """Translate Desktop/CLI/tool card field updates into ``PATCH /v1/cards/{id}``."""
    cli = client or AuroraKanbanClient()
    body: dict[str, Any] = {"actor": actor}
    field_map = {
        "title": "title",
        "body": "body",
        "lane": "lane",
        "tenant": "tenant",
        "project_id": "project_id",
        "status": "status",
        "priority": "priority",
        "assignee": "assignee",
        "human_approved": "human_approved",
        "required_capabilities": "required_capabilities",
        "runs_on": "required_capabilities",
        "requires": "required_capabilities",
        "skills": "skills",
        "model_tier": "model_tier",
        "model_override": "model_override",
        "provider_override": "provider_override",
        "reasoning_effort": "reasoning_effort",
        "workspace_kind": "workspace_kind",
        "branch_name": "branch_name",
        "completion_contract": "completion_contract",
        "block_kind": "block_kind",
        "blocking_question": "blocking_question",
        "human_request": "blocking_question",
        "blocking_choices": "blocking_choices",
        "result": "result",
        "metadata": "metadata",
    }
    for src_k, dst_k in field_map.items():
        if src_k in fields and fields[src_k] is not None:
            val = fields[src_k]
            if dst_k == "blocking_question" and isinstance(val, dict):
                val = val.get("action") or val.get("question") or json.dumps(val)
            body[dst_k] = val
    resp = cli.update_card(card_id, body)
    card = resp.get("card") or {}
    return {
        "ok": True,
        "source": "aurora",
        "card": card,
        "task": translate_card(card) if card else None,
        "unblocked_parents": resp.get("unblocked_parents") or [],
    }


def link_cards(
    parent_id: str,
    child_id: str,
    *,
    client: AuroraKanbanClient | None = None,
) -> dict[str, Any]:
    """Link Hermes ``parent_id`` (prerequisite) -> ``child_id`` (dependent) in Aurora.

    Aurora ``card_dependencies(parent_id=dependent, child_id=prerequisite)`` uses the inverse
    column naming from SQLite ``task_links(parent_id=prerequisite, child_id=dependent)``, so we
    register ``parent_id`` as a prerequisite (``child_id``) of ``child_id`` (the waiting card).
    """
    cli = client or AuroraKanbanClient()
    resp = cli.add_dependency(child_id, parent_id)
    return {"ok": True, "source": "aurora", "parent_id": parent_id, "child_id": child_id, "card": resp.get("card")}


def unlink_cards(
    parent_id: str,
    child_id: str,
    *,
    client: AuroraKanbanClient | None = None,
) -> dict[str, Any]:
    """Remove Hermes ``parent_id`` (prerequisite) -> ``child_id`` (dependent) link in Aurora."""
    cli = client or AuroraKanbanClient()
    resp = cli.remove_dependency(child_id, parent_id)
    return {"ok": True, "source": "aurora", "parent_id": parent_id, "child_id": child_id, "removed": True, "card": resp.get("card")}


def bulk_cards(
    action: str,
    task_ids: list[str],
    *,
    status: str | None = None,
    actor: str = "dashboard",
    note: str | None = None,
    client: AuroraKanbanClient | None = None,
) -> dict[str, Any]:
    cli = client or AuroraKanbanClient()
    results: list[dict[str, Any]] = []
    errors: list[dict[str, Any]] = []
    for tid in task_ids:
        try:
            if action in VALID_CARD_ACTIONS:
                cli.card_action(tid, action, actor=actor, note=note)
            elif action == "delete":
                cli.card_action(tid, "archive", actor=actor, note=note)
            elif action in ("move", "status") and status:
                cli.update_card(tid, {"status": status, "actor": actor})
            else:
                cli.update_card(tid, {"status": status or action, "actor": actor})
            results.append({"id": tid, "ok": True})
        except AuroraKanbanError as exc:
            errors.append({"id": tid, "error": str(exc)})
    return {"ok": not errors, "source": "aurora", "applied": len(results), "results": results, "errors": errors}


def get_governors_config(
    *,
    client: AuroraKanbanClient | None = None,
) -> dict[str, Any]:
    cli = client or AuroraKanbanClient()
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
            for l in lanes if l.get("name")
        },
        "fleet_max_slots": online_slots,
        "online_workers": sum(1 for w in workers if w.get("status") == "online"),
    }


def _build_schedule_metadata(
    *,
    reason: str = "",
    wake_check: str = "",
    wake_every: Any = None,
    until: str = "",
) -> dict[str, Any]:
    """Build structured Aurora schedule metadata so control-plane & wake runner can wake the card."""
    meta: dict[str, Any] = {}
    if reason:
        meta["schedule_reason"] = reason
    if wake_check:
        meta["wake_check"] = wake_check
        m_task = re.search(r"wait-check\s+task\s+(t_[0-9a-f]+)", wake_check)
        if m_task:
            woc: dict[str, Any] = {"card_id": m_task.group(1)}
            m_until_st = re.search(r"--until\s+([a-zA-Z0-9_,]+)", wake_check)
            if m_until_st:
                woc["until_statuses"] = [s.strip().lower() for s in m_until_st.group(1).split(",") if s.strip()]
            m_from_st = re.search(r"--from\s+([a-zA-Z0-9_,]+)", wake_check)
            if m_from_st:
                woc["from_statuses"] = [s.strip().lower() for s in m_from_st.group(1).split(",") if s.strip()]
            meta["wake_on_card"] = woc
    if wake_every is not None:
        try:
            meta["wake_every_seconds"] = max(30, int(wake_every))
        except (TypeError, ValueError):
            pass
    resolved_until = until
    if not resolved_until and reason:
        m_su = re.search(r"SCHEDULED_UNTIL=([0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z?)", reason)
        if m_su:
            resolved_until = m_su.group(1)
    if resolved_until:
        meta["scheduled_until"] = resolved_until
    return meta


def _parse_caps_arg(raw: Any) -> list[str]:
    caps: list[str] = []
    if isinstance(raw, str):
        caps = [x.strip() for x in raw.split(",") if x.strip()]
    elif isinstance(raw, (list, tuple)):
        for item in raw:
            caps.extend(x.strip() for x in str(item).split(",") if x.strip())
    return list(dict.fromkeys(caps))


def try_cli_dispatch(action: str, args: Any, *, client: AuroraKanbanClient | None = None) -> int | None:
    """Handle ``hermes kanban`` CLI verbs directly against Aurora when ``HERMES_AURORA_KANBAN=1``.

    Returns an integer shell exit code when handled, or ``None`` to fall through to SQLite CLI.
    """
    if not is_enabled():
        return None
    supported = {
        "list", "show", "create", "comment", "archive", "unblock", "release", "reclaim",
        "move", "complete", "block", "schedule", "edit", "link", "unlink", "governors", "lanes",
        "wait-check", "wait-comment",
    }
    if action not in supported:
        return None
    cli = client or AuroraKanbanClient()
    as_json = bool(getattr(args, "json", False))
    try:
        if action == "list":
            status = getattr(args, "status", None)
            lane = getattr(args, "board", None)
            if lane == "default":
                lane = None
            include_terminal = bool(getattr(args, "all", False) or status in TERMINAL_STATUSES)
            cards = cli.list_cards(status=status, lane=lane, include_terminal=include_terminal, limit=500)
            if as_json:
                print(json.dumps({"source": "aurora", "tasks": [translate_card(c) for c in cards]}, indent=2))
            else:
                print(f"Board: {lane or 'default'} (source: aurora, {len(cards)} cards)")
                for c in cards:
                    print(f"▶ {c['id']}  {str(c.get('status') or ''):9s}  {str(c.get('lane') or 'default'):10s}  {c.get('title', '')}")
            return 0
        if action == "show":
            tid = str(getattr(args, "task_id", None) or getattr(args, "id", "") or "").strip()
            if not tid:
                return None
            detail = get_card_detail(tid, client=cli)
            if as_json:
                print(json.dumps(detail, indent=2))
            else:
                t = detail["task"]
                print(f"{t['id']} [{t['status']}] ({t.get('lane', 'default')}) — {t['title']}")
                if t.get("body"):
                    print(f"\n{t['body']}\n")
                if t.get("result"):
                    print(f"Result:\n{t['result']}\n")
                if detail["runs"]:
                    print(f"Runs ({len(detail['runs'])}):")
                    for r in detail["runs"][:5]:
                        print(f"  - {r['id']} worker={r['worker_id']} status={r['status']} outcome={r['outcome']}")
                if detail["comments"]:
                    print(f"Comments ({len(detail['comments'])}):")
                    for cm in detail["comments"][-10:]:
                        print(f"  - [{cm['author']}] {cm['body']}")
            return 0
        if action == "create":
            title = str(getattr(args, "title", "") or "").strip()
            if not title:
                return None
            body = str(getattr(args, "body", "") or "")
            lane = str(getattr(args, "board", None) or getattr(args, "tenant", None) or "default")
            raw_st = getattr(args, "status", None) or getattr(args, "initial_status", None)
            if getattr(args, "triage", False):
                status = "triage"
            elif raw_st in (None, "", "running"):
                # kanban_parser defaults --initial-status="running" to mean "runnable" (ready for claim)
                status = "ready"
            else:
                status = str(raw_st)
            priority = int(getattr(args, "priority", 0) or 0)
            caps = _parse_caps_arg(getattr(args, "runs_on", None)) or _parse_caps_arg(getattr(args, "requires", None))
            parents = list(getattr(args, "parent", None) or getattr(args, "parents", None) or ())
            skills = _parse_caps_arg(getattr(args, "skills", None) or getattr(args, "skill", None))
            ws_kind = str(getattr(args, "workspace_kind", None) or getattr(args, "workspace", None) or "scratch")
            default_tid = str(os.environ.get("HERMES_KANBAN_TASK") or os.environ.get("HERMES_CONTROL_PLANE_CARD_ID") or "").strip()
            owning_sid = _resolve_create_owning_session(
                getattr(args, "session_id", None),
                default_tid=default_tid,
                src_env=os.environ,
                client=cli,
            )
            res = create_card_from_fields(
                title=title,
                body=body,
                lane=lane,
                status=status,
                priority=priority,
                created_by=str(getattr(args, "created_by", None) or "cli"),
                assignee=getattr(args, "assignee", None),
                required_capabilities=caps,
                skills=skills,
                model_override=getattr(args, "model_override", None) or getattr(args, "model", None),
                provider_override=getattr(args, "provider_override", None) or getattr(args, "provider", None),
                reasoning_effort=getattr(args, "reasoning_effort", None),
                workspace_kind=ws_kind,
                branch_name=getattr(args, "branch", None),
                owning_session_id=owning_sid,
                depends_on=parents,
                idempotency_key=getattr(args, "idempotency_key", None),
                client=cli,
            )
            if as_json:
                print(json.dumps(res, indent=2))
            else:
                print(res["card"]["id"])
            return 0
        if action == "comment":
            tid = str(getattr(args, "task_id", None) or getattr(args, "id", "") or "").strip()
            raw_txt = getattr(args, "text", None) or getattr(args, "body", None) or getattr(args, "message", "")
            body = (" ".join(str(x) for x in raw_txt) if isinstance(raw_txt, (list, tuple)) else str(raw_txt or "")).strip()
            if not tid or not body:
                return None
            res = post_card_comment(tid, body, author=str(getattr(args, "author", None) or "cli"), client=cli)
            if as_json:
                print(json.dumps(res, indent=2))
            else:
                print(f"Commented on {tid} (aurora)")
            return 0
        if action in ("archive", "unblock", "release", "reclaim"):
            raw_ids = getattr(args, "task_ids", None)
            tids = [str(x).strip() for x in raw_ids if str(x).strip()] if isinstance(raw_ids, (list, tuple)) else []
            if not tids:
                single = str(getattr(args, "task_id", None) or getattr(args, "id", "") or "").strip()
                if single:
                    tids = [single]
            if not tids:
                return None
            raw_note = getattr(args, "note", None) or getattr(args, "reason", None)
            note = (" ".join(str(x) for x in raw_note) if isinstance(raw_note, (list, tuple)) else (str(raw_note) if raw_note else None))
            results = [perform_card_action(tid, action, actor="cli", note=note, client=cli) for tid in tids]
            if as_json:
                print(json.dumps({"ok": True, "source": "aurora", "results": results}, indent=2))
            else:
                for tid in tids:
                    print(f"{action} OK on {tid} (aurora)")
            return 0
        if action == "move":
            tid = str(getattr(args, "task_id", None) or getattr(args, "id", "") or "").strip()
            new_st = str(getattr(args, "status", None) or getattr(args, "to", "") or "").strip()
            caps = _parse_caps_arg(getattr(args, "runs_on", None))
            if getattr(args, "pool", False) and "pool:worker" not in caps:
                caps.append("pool:worker")
            fields: dict[str, Any] = {}
            if new_st:
                fields["status"] = new_st
            if caps:
                fields["required_capabilities"] = caps
            if not tid or not fields:
                return None
            res = patch_card(tid, fields, actor="cli", client=cli)
            if as_json:
                print(json.dumps(res, indent=2))
            else:
                print(f"Moved {tid} -> {fields} (aurora)")
            return 0
        if action == "complete":
            raw_ids = getattr(args, "task_ids", None)
            tids = [str(x).strip() for x in raw_ids if str(x).strip()] if isinstance(raw_ids, (list, tuple)) else []
            if not tids:
                single = str(getattr(args, "task_id", None) or getattr(args, "id", "") or "").strip()
                if single:
                    tids = [single]
            if not tids:
                return None
            summary = getattr(args, "result", None) or getattr(args, "summary", None) or getattr(args, "note", None) or "Completed via CLI"
            results = [patch_card(tid, {"status": "done", "result": str(summary)}, actor="cli", client=cli) for tid in tids]
            if as_json:
                print(json.dumps({"ok": True, "source": "aurora", "results": results}, indent=2))
            else:
                for tid in tids:
                    print(f"Completed {tid} (aurora)")
            return 0
        if action == "block":
            tid = str(getattr(args, "task_id", None) or getattr(args, "id", "") or "").strip()
            if not tid:
                return None
            raw_reason = getattr(args, "reason", None) or getattr(args, "question", None) or "Blocked via CLI"
            reason = (" ".join(str(x) for x in raw_reason) if isinstance(raw_reason, (list, tuple)) else str(raw_reason)).strip() or "Blocked via CLI"
            block_kind = str(getattr(args, "kind", None) or "human")
            if block_kind == "human" and _SCHEDULED_UNTIL_RE.search(reason):
                block_kind = "time"
            res = patch_card(tid, {"status": "blocked", "block_kind": block_kind, "blocking_question": reason}, actor="cli", client=cli)
            if as_json:
                print(json.dumps(res, indent=2))
            else:
                print(f"Blocked {tid} (aurora)")
            return 0
        if action == "schedule":
            tid = str(getattr(args, "task_id", None) or getattr(args, "id", "") or "").strip()
            if not tid:
                return None
            raw_reason = getattr(args, "reason", None) or getattr(args, "note", None)
            reason = (" ".join(str(x) for x in raw_reason) if isinstance(raw_reason, (list, tuple)) else (str(raw_reason) if raw_reason else "")).strip()
            wake_check = str(getattr(args, "wake_check", None) or getattr(args, "check", None) or "").strip()
            wake_every = getattr(args, "every", None) or getattr(args, "wake_every", None)
            until = str(getattr(args, "until", None) or getattr(args, "scheduled_until", None) or "").strip()
            fields: dict[str, Any] = {"status": "scheduled"}
            meta = _build_schedule_metadata(reason=reason, wake_check=wake_check, wake_every=wake_every, until=until)
            if meta:
                fields["metadata"] = meta
            res = patch_card(tid, fields, actor="cli", client=cli)
            if reason:
                post_card_comment(tid, f"Scheduled: {reason}", author="cli", client=cli)
            if as_json:
                print(json.dumps(res, indent=2))
            else:
                print(f"Scheduled {tid} (aurora)")
            return 0
        if action == "wait-check":
            target_id = str(
                getattr(args, "target_id", None)
                or getattr(args, "task_id", None)
                or getattr(args, "id", None)
                or ""
            ).strip()
            if not target_id:
                return None
            detail = cli.get_card(target_id)
            card = detail.get("card") if isinstance(detail, dict) and isinstance(detail.get("card"), dict) else detail
            cur_status = str((card or {}).get("status") or "").strip().lower()
            raw_until = getattr(args, "until", None)
            raw_from = getattr(args, "from_status", None) or getattr(args, "from", None)
            if raw_until:
                wanted = {s.strip().lower() for s in str(raw_until).split(",") if s.strip()}
                ready = cur_status in wanted
            elif raw_from:
                still_in = {s.strip().lower() for s in str(raw_from).split(",") if s.strip()}
                ready = cur_status not in still_in
            else:
                ready = cur_status in TERMINAL_STATUSES
            if not as_json:
                print(f"{target_id}: status={cur_status} ready={ready} (aurora)")
            else:
                print(json.dumps({"ok": ready, "task_id": target_id, "status": cur_status, "source": "aurora"}))
            return 0 if ready else 1
        if action == "wait-comment":
            target_id = str(getattr(args, "task_id", None) or getattr(args, "id", None) or "").strip()
            if not target_id:
                return None
            detail = cli.get_card(target_id)
            comments = list(detail.get("comments") or []) if isinstance(detail, dict) else []
            after_id = getattr(args, "after_id", None)
            from_card = str(getattr(args, "from_card", None) or "").strip()
            skip_system = bool(getattr(args, "skip_system", False))
            matched = False
            for cm in comments:
                cm_id = cm.get("id")
                try:
                    if after_id is not None and int(cm_id) <= int(after_id):
                        continue
                except (TypeError, ValueError):
                    pass
                author = str(cm.get("author") or "").strip().lower()
                if skip_system and author in ("system", "control-plane", "worker-scaler", "wake-runner"):
                    continue
                if from_card and from_card not in str(cm.get("body") or "") and from_card not in author:
                    continue
                matched = True
                break
            return 0 if matched else 1
        if action == "edit":
            tid = str(getattr(args, "task_id", None) or getattr(args, "id", "") or "").strip()
            if not tid:
                return None
            fields = {}
            for attr, dst in (
                ("title", "title"), ("body", "body"), ("priority", "priority"), ("assignee", "assignee"),
                ("model", "model_override"), ("provider", "provider_override"),
                ("reasoning_effort", "reasoning_effort"), ("branch", "branch_name"),
            ):
                val = getattr(args, attr, None)
                if val is not None:
                    fields[dst] = val
            if not fields:
                return None
            res = patch_card(tid, fields, actor="cli", client=cli)
            if as_json:
                print(json.dumps(res, indent=2))
            else:
                print(f"Updated {tid} (aurora)")
            return 0
        if action == "link":
            parent_id = str(getattr(args, "parent_id", None) or getattr(args, "parent", "") or "").strip()
            child_id = str(getattr(args, "child_id", None) or getattr(args, "child", "") or "").strip()
            if not parent_id or not child_id:
                return None
            res = link_cards(parent_id, child_id, client=cli)
            if as_json:
                print(json.dumps(res, indent=2))
            else:
                print(f"Linked {parent_id} -> {child_id} (aurora)")
            return 0
        if action == "unlink":
            parent_id = str(getattr(args, "parent_id", None) or getattr(args, "parent", "") or "").strip()
            child_id = str(getattr(args, "child_id", None) or getattr(args, "child", "") or "").strip()
            if not parent_id or not child_id:
                return None
            res = unlink_cards(parent_id, child_id, client=cli)
            if as_json:
                print(json.dumps(res, indent=2))
            else:
                print(f"Unlinked {parent_id} -/-> {child_id} (aurora)")
            return 0
        if action in ("governors", "lanes"):
            cfg = get_governors_config(client=cli)
            if as_json:
                print(json.dumps(cfg, indent=2))
            else:
                print(f"Aurora Governors ({cfg['control_plane_url']}, {cfg['online_workers']} online workers / {cfg['fleet_max_slots']} slots):")
                for l in cfg["lanes"]:
                    print(f"  {l['name']:12s} paused={str(l['paused']):5s} approval={str(l['require_human_approval']):5s} cap={str(l['daily_card_cap']):4s} running={l['running']} ready={l['ready']} blocked={l['blocked']}")
            return 0
    except AuroraKanbanError:
        return None
    return None


def try_tool_dispatch(
    tool_name: str,
    args: Mapping[str, Any],
    *,
    client: AuroraKanbanClient | None = None,
    env: Mapping[str, str] | None = None,
) -> str | None:
    """Route agent ``tools/kanban_tools.py`` calls directly to Aurora `:8780` when ``HERMES_AURORA_KANBAN=1``.

    Returns a JSON string response when handled (zero ``kanban.db`` opens), or ``None`` if disabled/unsupported.
    """
    src_env = os.environ if env is None else env
    if not is_enabled(src_env):
        return None
    supported = {
        "kanban_create", "kanban_comment", "kanban_complete", "kanban_block", "kanban_schedule",
        "kanban_list", "kanban_show", "kanban_move", "kanban_link", "kanban_unlink",
        "kanban_archive", "kanban_unblock", "kanban_heartbeat",
    }
    if tool_name not in supported:
        return None

    cli = client or AuroraKanbanClient(env=src_env)
    a = dict(args or {})
    default_tid = str(src_env.get("HERMES_KANBAN_TASK") or src_env.get("HERMES_CONTROL_PLANE_CARD_ID") or "").strip()
    tid = str(a.get("task_id") or a.get("id") or default_tid).strip()
    actor = str(a.get("author") or src_env.get("HERMES_PROFILE") or "agent").strip() or "agent"

    try:
        if tool_name == "kanban_list":
            status = a.get("status")
            lane = a.get("board") or a.get("tenant")
            if lane == "default":
                lane = None
            limit = int(a.get("limit") or 50)
            include_terminal = bool(a.get("include_terminal") or a.get("all") or status in TERMINAL_STATUSES)
            cards = cli.list_cards(
                status=str(status) if status else None,
                lane=str(lane) if lane else None,
                owning_session_id=str(a["session_id"]) if a.get("session_id") else None,
                include_terminal=include_terminal,
                limit=max(1, min(limit, 500)),
            )
            return json.dumps({"ok": True, "source": "aurora", "tasks": [translate_card(c) for c in cards]})

        if tool_name == "kanban_show":
            if not tid:
                return json.dumps({"ok": False, "error": "task_id is required"})
            detail = get_card_detail(tid, client=cli)
            return json.dumps({"ok": True, **detail})

        if tool_name == "kanban_create":
            title = str(a.get("title") or "").strip()
            if not title:
                return json.dumps({"ok": False, "error": "title is required"})
            caps = _parse_caps_arg(a.get("runs_on")) or _parse_caps_arg(a.get("requires"))
            skills = _parse_caps_arg(a.get("skills"))
            parents = list(a.get("parents") or a.get("depends_on") or ())
            lane = str(a.get("board") or a.get("tenant") or "default").strip() or "default"
            raw_st = a.get("status") or a.get("initial_status")
            if a.get("triage"):
                status = "triage"
            elif raw_st in (None, "", "running"):
                status = "ready"
            else:
                status = str(raw_st)
            owning_sid = _resolve_create_owning_session(
                a.get("session_id"),
                default_tid=default_tid,
                src_env=src_env,
                client=cli,
            )
            res = create_card_from_fields(
                title=title,
                body=str(a.get("body") or ""),
                lane=lane,
                status=status,
                priority=int(a.get("priority") or 0),
                created_by=str(a.get("created_by") or actor),
                assignee=a.get("assignee"),
                required_capabilities=caps,
                skills=skills,
                model_override=a.get("model_override") or a.get("model"),
                provider_override=a.get("provider_override") or a.get("provider"),
                reasoning_effort=a.get("reasoning_effort"),
                workspace_kind=str(a.get("workspace_kind") or a.get("workspace") or "scratch"),
                branch_name=a.get("branch_name") or a.get("branch"),
                owning_session_id=owning_sid,
                depends_on=parents,
                idempotency_key=a.get("idempotency_key"),
                client=cli,
            )
            return json.dumps({"ok": True, "task_id": res["card"]["id"], **res})

        if tool_name == "kanban_comment":
            body = str(a.get("body") or a.get("message") or "").strip()
            if not tid or not body:
                return json.dumps({"ok": False, "error": "task_id and body are required"})
            res = post_card_comment(tid, body, author=actor, client=cli)
            return json.dumps({"ok": True, "task_id": tid, **res})

        if tool_name == "kanban_complete":
            if not tid:
                return json.dumps({"ok": False, "error": "task_id is required"})
            summary = str(a.get("result") or a.get("summary") or "Completed").strip()
            run_id = str(src_env.get("HERMES_CONTROL_PLANE_RUN_ID") or "").strip()
            lease_tok = str(src_env.get("HERMES_CONTROL_PLANE_LEASE_TOKEN") or "").strip()
            if run_id and lease_tok and tid == default_tid:
                try:
                    resp = cli._request(
                        "POST",
                        f"/v1/leases/{urllib.parse.quote(run_id, safe='')}/complete",
                        body={"lease_token": lease_tok, "summary": summary[:240], "result": summary, "next_status": "done"},
                    )
                    return json.dumps({"ok": True, "source": "aurora", "task_id": tid, **resp})
                except AuroraKanbanError:
                    pass
            res = patch_card(tid, {"status": "done", "result": summary}, actor=actor, client=cli)
            return json.dumps({"task_id": tid, **res})

        if tool_name == "kanban_block":
            if not tid:
                return json.dumps({"ok": False, "error": "task_id is required"})
            question = str(a.get("reason") or a.get("question") or a.get("human_request") or "Blocked").strip()
            block_kind = str(a.get("block_kind") or a.get("kind") or "human")
            if block_kind == "human" and _SCHEDULED_UNTIL_RE.search(question):
                block_kind = "time"
            run_id = str(src_env.get("HERMES_CONTROL_PLANE_RUN_ID") or "").strip()
            lease_tok = str(src_env.get("HERMES_CONTROL_PLANE_LEASE_TOKEN") or "").strip()
            if run_id and lease_tok and tid == default_tid:
                try:
                    resp = cli._request(
                        "POST",
                        f"/v1/leases/{urllib.parse.quote(run_id, safe='')}/block",
                        body={"lease_token": lease_tok, "block_kind": block_kind, "question": question, "choices": list(a.get("choices") or ())},
                    )
                    return json.dumps({"ok": True, "source": "aurora", "task_id": tid, **resp})
                except AuroraKanbanError:
                    pass
            res = patch_card(tid, {"status": "blocked", "block_kind": block_kind, "blocking_question": question}, actor=actor, client=cli)
            return json.dumps({"task_id": tid, **res})

        if tool_name == "kanban_schedule":
            if not tid:
                return json.dumps({"ok": False, "error": "task_id is required"})
            reason = str(a.get("reason") or a.get("note") or "").strip()
            wake_check = str(a.get("wake_check") or a.get("check_cmd") or a.get("check") or "").strip()
            wake_every = a.get("wake_every") or a.get("every") or a.get("wake_every_seconds")
            until = str(a.get("until") or a.get("scheduled_until") or "").strip()
            fields: dict[str, Any] = {"status": "scheduled"}
            meta = _build_schedule_metadata(reason=reason, wake_check=wake_check, wake_every=wake_every, until=until)
            if meta:
                fields["metadata"] = meta
            res = patch_card(tid, fields, actor=actor, client=cli)
            if reason:
                try:
                    post_card_comment(tid, f"Scheduled: {reason}", author=actor, client=cli)
                except AuroraKanbanError:
                    pass
            return json.dumps({"task_id": tid, **res})

        if tool_name == "kanban_move":
            new_st = str(a.get("status") or a.get("to") or "").strip()
            if not tid or not new_st:
                return json.dumps({"ok": False, "error": "task_id and status are required"})
            res = patch_card(tid, {"status": new_st}, actor=actor, client=cli)
            return json.dumps({"task_id": tid, **res})

        if tool_name == "kanban_link":
            parent_id = str(a.get("parent_id") or a.get("parent") or tid).strip()
            child_id = str(a.get("child_id") or a.get("child") or "").strip()
            if not parent_id or not child_id:
                return json.dumps({"ok": False, "error": "parent_id and child_id are required"})
            return json.dumps(link_cards(parent_id, child_id, client=cli))

        if tool_name == "kanban_unlink":
            parent_id = str(a.get("parent_id") or a.get("parent") or tid).strip()
            child_id = str(a.get("child_id") or a.get("child") or "").strip()
            if not parent_id or not child_id:
                return json.dumps({"ok": False, "error": "parent_id and child_id are required"})
            return json.dumps(unlink_cards(parent_id, child_id, client=cli))

        if tool_name in ("kanban_archive", "kanban_unblock"):
            if not tid:
                return json.dumps({"ok": False, "error": "task_id is required"})
            act = "archive" if tool_name == "kanban_archive" else "unblock"
            note = a.get("reason") or a.get("note")
            res = perform_card_action(tid, act, actor=actor, note=str(note) if note else None, client=cli)
            return json.dumps({"ok": True, "source": "aurora", "task_id": tid, **res})

        if tool_name == "kanban_heartbeat":
            run_id = str(src_env.get("HERMES_CONTROL_PLANE_RUN_ID") or "").strip()
            lease_tok = str(src_env.get("HERMES_CONTROL_PLANE_LEASE_TOKEN") or "").strip()
            if run_id and lease_tok:
                resp = cli._request(
                    "POST",
                    f"/v1/leases/{urllib.parse.quote(run_id, safe='')}/heartbeat",
                    body={"lease_token": lease_tok, "lease_ttl_seconds": 90},
                )
                return json.dumps({"ok": True, "source": "aurora", **resp})
            return json.dumps({"ok": True, "source": "aurora", "noop": True})
    except AuroraKanbanError as exc:
        return json.dumps({"ok": False, "source": "aurora", "error": str(exc), "status": exc.status})
    return None


_NONHUMAN_BLOCK_KINDS: frozenset[str] = frozenset({"dependency", "time", "transient", "assignment"})
_SCHEDULED_UNTIL_RE = re.compile(
    r"SCHEDULED_UNTIL=(\d{4}-\d{2}-\d{2})[T ](\d{2}:\d{2})(?::(\d{2}))?Z?",
    re.IGNORECASE,
)
_WAKE_CARD_RE = re.compile(r"\bwait-check\s+task\s+(t_[0-9a-f]+)\b", re.IGNORECASE)
_CARD_ID_RE = re.compile(r"\bt_[0-9a-f]{8,}\b")
_GH_PR_VIEW_RE = re.compile(r"\bgh\s+pr\s+view\s+(\d+)\b", re.IGNORECASE)
_GH_REPO_RE = re.compile(r"(?:--repo|-R)\s+[\"']?([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)[\"']?")


def _aurora_panel_human_request(card: Mapping[str, Any]) -> dict[str, Any] | None:
    """Build a ``session-panel``-compatible ``human_request`` for a live Aurora red ask."""
    status = str(card.get("status") or "")
    block_kind = str(card.get("block_kind") or "").strip().lower()
    if not card.get("red") or status not in ("blocked", "triage") or block_kind in _NONHUMAN_BLOCK_KINDS:
        return None
    q = str(card.get("blocking_question") or card.get("last_error") or "").strip()
    title = str(card.get("title") or f"Card {card.get('id')} needs input").strip()
    first_sentence = re.split(r"(?<=[.!?])\s+|\n+", q, maxsplit=1)[0].strip() if q else ""
    action = (first_sentence or title)[:200]
    raw_choices = card.get("blocking_choices") if isinstance(card.get("blocking_choices"), list) else []
    norm_choices: list[dict[str, str]] = []
    seen_vals: set[str] = set()
    for ch in raw_choices:
        if not isinstance(ch, Mapping):
            continue
        lbl = str(ch.get("label") or "").strip()[:60]
        val = str(ch.get("value") or ch.get("id") or lbl).strip()[:120]
        if lbl and val and val not in seen_vals:
            seen_vals.add(val)
            norm_choices.append({"label": lbl, "value": val})
    hr: dict[str, Any] = {
        "question": q or title,
        "kind": card.get("block_kind") or "human",
        "action": action,
        "why_human": "Only you can: review and unblock or rescope this card.",
        "interaction": "approval" if 2 <= len(norm_choices) <= 6 else "reply",
        "scope": q or title,
        "evidence": f"Aurora open ask on {card.get('id')}",
    }
    if 2 <= len(norm_choices) <= 6:
        hr["choices"] = norm_choices
    return hr


def _aurora_wait_for_panel(card: Mapping[str, Any]) -> dict[str, Any] | None:
    """Translate Aurora's ``blocking_question`` / ``metadata`` wait fields into ``session-panel`` ``wait`` shape."""
    status = str(card.get("status") or "")
    if status not in ("blocked", "scheduled", "triage"):
        return None
    meta = card.get("metadata") if isinstance(card.get("metadata"), Mapping) else {}
    block_kind = str(card.get("block_kind") or "").strip().lower()
    waiting_since = _parse_iso_epoch_s(card.get("blocked_at")) or _parse_iso_epoch_s(card.get("updated_at"))

    if card.get("red") and status in ("blocked", "triage") and block_kind not in _NONHUMAN_BLOCK_KINDS:
        out: dict[str, Any] = {"wait_state": "human"}
        if waiting_since is not None:
            out["waiting_since"] = waiting_since
        return out

    blocking_q = str(card.get("blocking_question") or "").strip()
    schedule_reason = str(meta.get("schedule_reason") or "").strip()
    wake_check = str(meta.get("wake_check") or "").strip()
    wake_on_card = meta.get("wake_on_card") if isinstance(meta.get("wake_on_card"), Mapping) else {}
    reason_text = blocking_q or schedule_reason

    def _base(waiting_on: str, **extra: Any) -> dict[str, Any]:
        w: dict[str, Any] = {"wait_state": "waiting", "waiting_on": waiting_on}
        if waiting_since is not None:
            w["waiting_since"] = waiting_since
        w.update(extra)
        return w

    # 1. Explicit card wake (wake_on_card or `hermes kanban wait-check task t_...`)
    target_cid = str(wake_on_card.get("card_id") or "").strip()
    if not target_cid and wake_check:
        m_wc = _WAKE_CARD_RE.search(wake_check)
        if m_wc:
            target_cid = m_wc.group(1)
    if target_cid and target_cid != str(card.get("id") or ""):
        extra: dict[str, Any] = {"watching": [target_cid], "next_actor": f"card {target_cid}"}
        m_until = _SCHEDULED_UNTIL_RE.search(reason_text)
        if m_until:
            due = _parse_iso_epoch_s(f"{m_until.group(1)}T{m_until.group(2)}:{m_until.group(3) or '00'}Z")
            prereq = _SCHEDULED_UNTIL_RE.sub("", reason_text).strip(" —-:\n\t")
            extra["prerequisite"] = (prereq or f"waiting on {target_cid}")[:200]
            if due is not None:
                extra["backstop_at"] = due
        return _base(f"producer card {target_cid}", **extra)

    # 2. GitHub PR wake_check (`gh pr view <N> --repo <owner/repo>`)
    if wake_check:
        m_pr = _GH_PR_VIEW_RE.search(wake_check)
        if m_pr:
            pr_num = m_pr.group(1)
            m_repo = _GH_REPO_RE.search(wake_check)
            repo = m_repo.group(1) if m_repo else ""
            url = f"https://github.com/{repo}/pull/{pr_num}" if repo else ""
            ext_meta = meta.get("external_watch") if isinstance(meta.get("external_watch"), Mapping) else {}
            job_word = str(ext_meta.get("job") or "").strip()
            external: dict[str, Any] = {"job": "open" if not job_word or job_word == "unknown" else job_word}
            if url:
                external["url"] = url
            label = f"PR #{pr_num} {url}".strip()
            return _base(label, external=external)

    # 3. Canonical clock wait or backstop (`SCHEDULED_UNTIL=YYYY-MM-DDTHH:MM:SSZ`)
    m_until = _SCHEDULED_UNTIL_RE.search(reason_text)
    if m_until:
        date_s, hhmm_s, sec_s = m_until.group(1), m_until.group(2), m_until.group(3) or "00"
        due = _parse_iso_epoch_s(f"{date_s}T{hhmm_s}:{sec_s}Z")
        prereq = _SCHEDULED_UNTIL_RE.sub("", reason_text).strip(" —-:\n\t")
        first_part = re.split(r"(?<=[.!?])\s+|\n+", prereq, maxsplit=1)[0].strip() if prereq else ""
        prereq_short = (first_part or prereq or "scheduled check")[:200]
        is_clock_only = bool(re.search(r"\bclock[- ]only\b", prereq, re.IGNORECASE))
        next_actor = "the clock"
        is_backstop = False
        if not is_clock_only:
            if re.search(r"\bmerge\s+queue\b|\btrain\b", prereq, re.IGNORECASE):
                next_actor = "merge queue"
                is_backstop = True
            elif re.search(r"\bCI\b|\bPR\s*#\d+", prereq):
                next_actor = "CI"
                is_backstop = True
            elif wake_check:
                next_actor = "wake check"
                is_backstop = True
        clock_fields: dict[str, Any] = {
            "prerequisite": prereq_short,
            "next_actor": next_actor,
        }
        if is_backstop and due is not None:
            clock_fields["backstop_at"] = due
        return _base(f"the clock until {date_s} {hhmm_s} UTC", **clock_fields)

    # 4. Dependency block text naming a card id
    if block_kind == "dependency" and reason_text:
        m_cid = _CARD_ID_RE.search(reason_text)
        if m_cid and m_cid.group(0) != str(card.get("id") or ""):
            return _base(f"producer card {m_cid.group(0)}")

    # 5. Any remaining explicit reason or wake_check
    fallback = reason_text or wake_check
    if fallback:
        first_part = re.split(r"(?<=[.!?])\s+|\n+", fallback, maxsplit=1)[0].strip() or fallback
        return _base(first_part[:200])
    return None


def _enrich_panel_task(
    card: Mapping[str, Any],
    translated: dict[str, Any],
    *,
    gateway: str,
    profile: str,
) -> dict[str, Any]:
    """Attach owner coordinates, structured wait, and panel-compatible human_request onto a translated task."""
    translated["gateway"] = gateway
    translated["home_gateway"] = gateway
    translated["profile"] = profile
    wait = _aurora_wait_for_panel(card)
    if wait is not None:
        translated["wait"] = wait
    hr = _aurora_panel_human_request(card)
    if hr is not None:
        translated["human_request"] = hr
    elif str(card.get("block_kind") or "").strip().lower() in _NONHUMAN_BLOCK_KINDS:
        translated["human_request"] = None
    return translated


def _panel_parent_ref(
    parent_card: Mapping[str, Any],
    *,
    gateway: str,
    profile: str,
) -> dict[str, Any]:
    pid = str(parent_card.get("id") or "")
    pboard = str(parent_card.get("lane") or "default")
    return {
        "id": pid,
        "title": str(parent_card.get("title") or ""),
        "status": str(parent_card.get("status") or "todo"),
        "board": pboard,
        "gateway": gateway,
        "home_gateway": gateway,
        "profile": profile,
    }


def session_tasks_for_panel(
    session_ids: list[str] | tuple[str, ...],
    statuses: list[str] | tuple[str, ...] | None = None,
    *,
    client: AuroraKanbanClient | None = None,
) -> list[dict[str, Any]]:
    """Return Aurora-owned cards for ``session-panel`` ``CoreReaders._session_tasks`` (zero SQLite)."""
    cli = client or AuroraKanbanClient()
    gw, prof = _resolve_gateway_profile()
    want_statuses = set(statuses) if statuses else None
    include_terminal = bool(want_statuses is None or (want_statuses & TERMINAL_STATUSES))
    seen: set[str] = set()
    raw_by_id: dict[str, Mapping[str, Any]] = {}
    rows: list[dict[str, Any]] = []
    for sid in dict.fromkeys(str(s).strip() for s in session_ids if str(s).strip()):
        cards = cli.list_cards(owning_session_id=sid, include_terminal=include_terminal, limit=200)
        for card in cards:
            cid = str(card.get("id") or "")
            if not cid or cid in seen:
                continue
            raw_by_id[cid] = card
            st = str(card.get("status") or "todo")
            if want_statuses is not None and st not in want_statuses:
                continue
            seen.add(cid)
            t = translate_card(card)
            board = str(card.get("lane") or "default")
            t["board"] = board
            t["key"] = f"{board}/{cid}"
            t["via"] = "session_id"
            t["session"] = sid
            t["source"] = "aurora"
            _enrich_panel_task(card, t, gateway=gw, profile=prof)
            rows.append(t)

    # Hydrate direct open parent references for cards with unmet dependencies so
    # dependency-blocked `todo` / stale-`ready` cards stay under WAITING (nested
    # under their parent) instead of falling through to READY as "execution reason unknown".
    parent_cache: dict[str, Mapping[str, Any] | None] = {}

    def _get_parent_card(pid: str) -> Mapping[str, Any] | None:
        if pid in raw_by_id:
            return raw_by_id[pid]
        if pid in parent_cache:
            return parent_cache[pid]
        try:
            res = cli.get_card(pid)
            pcard = res.get("card") if isinstance(res, Mapping) else None
            parent_cache[pid] = pcard if isinstance(pcard, Mapping) and pcard.get("id") else None
        except Exception:
            parent_cache[pid] = None
        return parent_cache[pid]

    for row in rows:
        if row.get("status") in TERMINAL_STATUSES or int(row.get("unmet_dependencies") or 0) <= 0:
            continue
        cid = str(row["id"])
        try:
            detail_raw = cli.get_card(cid)
        except Exception:
            continue
        deps = detail_raw.get("dependencies") if isinstance(detail_raw, Mapping) else None
        if not isinstance(deps, list) or not deps:
            continue
        for pid in deps:
            if not isinstance(pid, str) or not pid or pid == cid:
                continue
            pcard = _get_parent_card(pid)
            if pcard is not None and str(pcard.get("status") or "") in TERMINAL_STATUSES:
                continue
            ref = (
                _panel_parent_ref(pcard, gateway=gw, profile=prof)
                if pcard is not None
                else {"id": pid, "status": "unknown", "board": row["board"], "gateway": gw, "profile": prof}
            )
            row["upstream"] = ref
            if row.get("status") == "ready":
                # Aurora leases never claim a card with unmet_dependencies > 0;
                # present it as dependency-waiting rather than falsely READY.
                row["status"] = "todo"
                row["blocked_upstream"] = ref
            break
    return rows


def session_card_detail_for_panel(
    card_id: str,
    *,
    board: str = "default",
    client: AuroraKanbanClient | None = None,
) -> dict[str, Any] | None:
    """Return slim ``{detail, board}`` dict for ``session-panel`` ``CoreReaders._card`` (zero SQLite)."""
    cli = client or AuroraKanbanClient()
    gw, prof = _resolve_gateway_profile()
    try:
        raw = cli.get_card(card_id)
    except AuroraKanbanError as exc:
        if exc.status == 404:
            return None
        raise
    card = raw.get("card") if isinstance(raw, Mapping) else None
    if not isinstance(card, Mapping) or not card.get("id"):
        return None
    runs_raw = raw.get("runs") or []
    comments_raw = raw.get("comments") or []
    deps = [d for d in (raw.get("dependencies") or ()) if isinstance(d, str) and d]
    task_d = translate_card(card)
    lane = str(task_d.get("lane") or board or "default")
    task_d["board"] = lane
    _enrich_panel_task(card, task_d, gateway=gw, profile=prof)

    # Hydrate direct dependency parents plus any wake_on_card target so `wait_target`
    # and `wait_parents` can resolve titles, statuses, and two-hop wait chains.
    link_ids: list[str] = list(deps)
    meta = card.get("metadata") if isinstance(card.get("metadata"), Mapping) else {}
    wake_on_card = meta.get("wake_on_card") if isinstance(meta.get("wake_on_card"), Mapping) else {}
    wake_cid = str(wake_on_card.get("card_id") or "").strip()
    if wake_cid and wake_cid != card_id and wake_cid not in link_ids:
        link_ids.append(wake_cid)
    wake_check = str(meta.get("wake_check") or "").strip()
    if wake_check:
        m_wc = _WAKE_CARD_RE.search(wake_check)
        if m_wc and m_wc.group(1) != card_id and m_wc.group(1) not in link_ids:
            link_ids.append(m_wc.group(1))

    link_tasks: list[dict[str, Any]] = []
    for lid in link_ids[:8]:
        try:
            lraw = cli.get_card(lid)
        except Exception:
            continue
        lcard = lraw.get("card") if isinstance(lraw, Mapping) else None
        if not isinstance(lcard, Mapping) or not lcard.get("id"):
            continue
        lt = translate_card(lcard)
        lt["board"] = str(lt.get("lane") or lane or "default")
        _enrich_panel_task(lcard, lt, gateway=gw, profile=prof)
        link_tasks.append(lt)

    runs_out = [
        {
            "id": str(r.get("id") or ""),
            "task_id": card_id,
            "worker_id": r.get("worker_id"),
            "status": r.get("status"),
            "outcome": r.get("outcome"),
            "model_used": r.get("model_used"),
            "provider_used": r.get("provider_used"),
            "summary": r.get("summary"),
            "error": r.get("error"),
            "started_at": _parse_iso_epoch_s(r.get("started_at")),
            "ended_at": _parse_iso_epoch_s(r.get("ended_at")),
            "last_heartbeat_at": _parse_iso_epoch_s(r.get("last_heartbeat_at")),
        }
        for r in runs_raw
    ]
    comments_out = [
        {
            "id": c.get("id"),
            "task_id": card_id,
            "author": c.get("author") or "user",
            "body": c.get("body") or "",
            "created_at": _parse_iso_epoch_s(c.get("created_at")),
        }
        for c in comments_raw
    ]
    slim_detail = {
        "task": task_d,
        "runs": runs_out,
        "comments": comments_out,
        "events": [],
        "parents": [{"id": d} for d in deps],
        "children": [],
        "attachments": [],
        "source": "aurora",
        "owner": gw,
        "links": {"parents": deps, "children": []},
        "link_tasks": link_tasks,
    }
    return {"detail": slim_detail, "board": lane}


_OPEN_CARDS_CACHE: tuple[float, list[dict[str, Any]]] | None = None
_OPEN_CARDS_CACHE_TTL_S = 3.0


def _resolve_gateway_profile() -> tuple[str, str]:
    """Resolve the local canonical ``(gateway, profile)`` scope matching Desktop session identities."""
    gw: str | None = None
    prof: str | None = None
    try:
        from pathlib import Path
        from hermes_cli.kanban_execution_observations import card_scope
        from hermes_constants import get_hermes_home

        gw, prof = card_scope(Path(get_hermes_home()) / "kanban.db")
    except Exception:
        pass
    if not prof:
        try:
            from hermes_cli.profiles import current_profile_name

            prof = current_profile_name("default") or "default"
        except Exception:
            prof = "default"
    if not gw:
        host = (socket.gethostname() or "hub").strip()
        gw = "hub" if host == "hermes-hub" else host
    return str(gw), str(prof or "default")


def _card_board_slug(card: Mapping[str, Any]) -> str:
    meta = card.get("metadata") if isinstance(card.get("metadata"), Mapping) else {}
    return str(meta.get("board") or "default").strip() or "default"


def _card_linked_sessions(card: Mapping[str, Any]) -> list[str]:
    out: list[str] = []
    sid = card.get("owning_session_id")
    if isinstance(sid, str) and sid.strip():
        out.append(sid.strip())
    meta = card.get("metadata") if isinstance(card.get("metadata"), Mapping) else {}
    for key in ("creator_chats", "linked_sessions"):
        raw = meta.get(key)
        if isinstance(raw, (list, tuple)):
            for item in raw:
                if isinstance(item, str) and item.strip():
                    out.append(item.strip())
                elif isinstance(item, Mapping):
                    cs = item.get("chat_session") or item.get("session_id")
                    if isinstance(cs, str) and cs.strip():
                        out.append(cs.strip())
    return list(dict.fromkeys(out))


def _is_human_ask_card(card: Mapping[str, Any]) -> bool:
    st = str(card.get("status") or "")
    if st in TERMINAL_STATUSES:
        return False
    bk = str(card.get("block_kind") or "").strip().lower()
    if bk in _NONHUMAN_BLOCK_KINDS or int(card.get("unmet_dependencies") or 0) > 0:
        return False
    if "red" in card and card.get("red") is False:
        return False
    return bool(card.get("red")) or (st == "blocked" and bk in ("", "human", "needs_input"))


def _cached_open_cards(cli: AuroraKanbanClient) -> list[dict[str, Any]]:
    global _OPEN_CARDS_CACHE
    now = time.monotonic()
    if _OPEN_CARDS_CACHE is not None and (now - _OPEN_CARDS_CACHE[0]) < _OPEN_CARDS_CACHE_TTL_S:
        return _OPEN_CARDS_CACHE[1]
    cards = cli.list_cards(include_terminal=False, limit=500)
    _OPEN_CARDS_CACHE = (now, cards)
    return cards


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
    cli = client or AuroraKanbanClient()
    lanes_raw = cli.list_lanes()
    open_cards = cli.list_cards(include_terminal=False, limit=500)
    workers = cli.list_workers()
    gw, prof = (gateway, profile) if (gateway and profile) else _resolve_gateway_profile()
    if gateway:
        gw = gateway
    if profile:
        prof = profile

    online_workers = [w for w in workers if w.get("status") == "online"]
    fleet_cap = sum(int(w.get("max_slots") or 0) for w in online_workers)
    fleet_running = sum(int(w.get("active_slots") or 0) for w in online_workers)

    status_keys = ("you", "ext", "gate", "worker", "run", "dep", "park", "triage", "other")
    total_status = dict.fromkeys(status_keys, 0)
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
        meta = lane_meta.get(name, {})
        cards = by_lane.get(name, [])
        paused = bool(meta.get("paused", False))
        req_approval = bool(meta.get("require_human_approval", False))
        share_pct = int(meta.get("target_share_pct") or 0)
        cap_day = meta.get("daily_card_cap")
        l_status = dict.fromkeys(status_keys, 0)
        running_n = ready_n = blocked_n = held_n = not_ready_n = 0
        for c in cards:
            st = str(c.get("status") or "todo")
            if st == "running":
                running_n += 1
                l_status["run"] += 1
                total_status["run"] += 1
            elif st == "blocked" or c.get("red"):
                blocked_n += 1
                bk = str(c.get("block_kind") or "").strip().lower()
                if bk == "dependency" or int(c.get("unmet_dependencies") or 0) > 0:
                    l_status["dep"] += 1
                    total_status["dep"] += 1
                    not_ready_n += 1
                elif bk == "time":
                    l_status["park"] += 1
                    total_status["park"] += 1
                    not_ready_n += 1
                elif bk in _NONHUMAN_BLOCK_KINDS or ("red" in c and c.get("red") is False):
                    l_status["other"] += 1
                    total_status["other"] += 1
                    not_ready_n += 1
                else:
                    l_status["you"] += 1
                    total_status["you"] += 1
                    board_slug = _card_board_slug(c)
                    linked_sids = _card_linked_sessions(c)
                    links = [
                        {"chat_gateway": gw, "chat_profile": prof, "chat_session": sid}
                        for sid in linked_sids
                    ]
                    attention_rows.append({
                        "id": str(c["id"]),
                        "key": f"{board_slug}/{c['id']}",
                        "title": str(c.get("title") or ""),
                        "lane": name,
                        "links": links,
                        "unlinked": not links,
                        "target": {"gateway": gw, "profile": prof, "board": board_slug},
                    })
            elif st == "ready":
                if paused or (req_approval and not c.get("human_approved", True)):
                    held_n += 1
                    l_status["gate"] += 1
                    total_status["gate"] += 1
                elif int(c.get("unmet_dependencies") or 0) > 0:
                    not_ready_n += 1
                    l_status["dep"] += 1
                    total_status["dep"] += 1
                else:
                    ready_n += 1
                    l_status["worker"] += 1
                    total_status["worker"] += 1
            elif st == "triage":
                not_ready_n += 1
                l_status["triage"] += 1
                total_status["triage"] += 1
            elif st == "scheduled":
                not_ready_n += 1
                l_status["park"] += 1
                total_status["park"] += 1
            else:
                not_ready_n += 1
                l_status["other"] += 1
                total_status["other"] += 1
        if running_n == 0 and ready_n == 0:
            idle_lanes.append(name)
        if held_n > 0:
            gates_out.append({
                "lane": name,
                "kind": "lane_paused" if paused else "lane_gate",
                "count": held_n,
                "linked": 0,
                "unlinked": {},
                "admitted_today": 0,
                "admit_per_day": cap_day,
            })
        fair_cap = max(1, round(fleet_cap * (share_pct / 100.0))) if fleet_cap and share_pct else fleet_cap
        lanes_out[name] = {
            "name": name,
            "share": share_pct,
            "paused": paused,
            "gated": paused or req_approval,
            "admit_per_day": cap_day,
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
                "cap": fair_cap,
                "in_share": min(running_n, fair_cap),
                "over": max(0, running_n - fair_cap),
                "wait": {k: v for k, v in l_status.items() if k not in ("you", "run") and v},
                "cap_kind": "fair share",
                "fleet_running": fleet_running,
                "idle_lanes": [n for n in idle_lanes if n != name],
            },
        }

    return {
        "configured": True,
        "source": "aurora",
        "planner": {
            "source": "aurora",
            "mode": "control-plane",
            "updated_at": datetime.now(timezone.utc).isoformat(),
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
            "state": "healthy",
            "source": "aurora",
            "held_total": sum(l["held"] for l in lanes_out.values()),
            "rows": [
                {
                    "lane": l["name"],
                    "paused": l["paused"],
                    "admit_per_day": l["admit_per_day"],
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
        "cards": [translate_card(c) for c in open_cards] if expanded else [],
    }


def annotate_kanban_activity_aurora(
    rows: list[dict[str, Any]],
    *,
    client: AuroraKanbanClient | None = None,
    gateway: str | None = None,
    profile: str | None = None,
) -> list[dict[str, Any]]:
    """Stamp Aurora-backed ``needs_you``, ``kanban_*``, and ``outcome.status`` on session rows (zero SQLite)."""
    if not rows:
        return rows
    cli = client or AuroraKanbanClient()
    cards = _cached_open_cards(cli) if client is None else cli.list_cards(include_terminal=False, limit=500)
    gw, prof = (gateway, profile) if (gateway and profile) else _resolve_gateway_profile()
    if gateway:
        gw = gateway
    if profile:
        prof = profile

    by_sid: dict[str, list[dict[str, Any]]] = {}
    for c in cards:
        for sid in _card_linked_sessions(c):
            by_sid.setdefault(sid, []).append(c)

    now = time.time()
    for row in rows:
        row["kanban_observed_at"] = now
        row.pop("kanban_unknown", None)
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

        running_cards = [c for c in owned if c.get("status") == "running"]
        blocked_cards = [c for c in owned if _is_human_ask_card(c)]
        parked_cards = [c for c in owned if c.get("status") in ("scheduled", "triage")]
        waiting_ids = sorted(str(c["id"]) for c in owned if c.get("id"))

        if owned:
            row["kanban_active"] = len(owned)
            row["kanban_waiting_on"] = waiting_ids[:50]
            row["kanban_parked"] = len(parked_cards)
        else:
            row.pop("kanban_active", None)
            row.pop("kanban_waiting_on", None)
            row.pop("kanban_parked", None)

        if running_cards:
            row["kanban_running"] = len(running_cards)
        else:
            row.pop("kanban_running", None)

        if blocked_cards:
            row["kanban_blocked"] = len(blocked_cards)
            asks = [
                {
                    "kind": "card",
                    "ref": f"{_card_board_slug(c)}/{c['id']}",
                    "question": str(c.get("blocking_question") or ""),
                }
                for c in blocked_cards
            ]
            row["needs_you"] = asks

            # Stamp canonical outcome.status envelope so Desktop's sidebar paints red and
            # lanes plugin's hasRedAskCoverage() + isAskOwner() + outcomeHasAsk() all pass.
            outcome = row.get("outcome")
            if not isinstance(outcome, dict):
                outcome = {}
                row["outcome"] = outcome
            existing_st = outcome.get("status") if isinstance(outcome.get("status"), dict) else {}
            existing_id = existing_st.get("identity") if isinstance(existing_st.get("identity"), dict) else {}
            existing_items = list(existing_st.get("items") or ()) if isinstance(existing_st.get("items"), list) else []
            existing_item_cids = {it.get("card_id") for it in existing_items if isinstance(it, dict)}
            merged_items = list(existing_items)
            for c in blocked_cards:
                if c["id"] not in existing_item_cids:
                    merged_items.append({
                        "card_id": str(c["id"]),
                        "state": "open",
                        "kind": "card",
                        "board": _card_board_slug(c),
                        "title": str(c.get("title") or ""),
                    })
            rev = existing_st.get("revision")
            gen = existing_st.get("generation")
            lineage_root = str(row.get("_lineage_root_id") or row.get("id") or "aurora")
            outcome["status"] = {
                **existing_st,
                "status_version": 1,
                "kind": "decision",
                "revision": rev if isinstance(rev, int) and rev >= 0 else 1,
                "generation": gen if isinstance(gen, int) and gen >= 0 else 1,
                "identity": {
                    "gateway": str(existing_id.get("gateway") or gw),
                    "profile": str(existing_id.get("profile") or row.get("profile") or prof),
                    "session_id": str(existing_id.get("session_id") or row.get("id") or ""),
                    "owner_epoch": str(existing_id.get("owner_epoch") or f"lineage:{lineage_root}"),
                },
                "coverage": {"state": "complete", "reasons": []},
                "presentation": {"stripe": "stuck", "reason_codes": ["needs_you"]},
                "items": merged_items,
            }
        else:
            row.pop("kanban_blocked", None)
            row.pop("needs_you", None)
    return rows


def get_lanes_held(lane: str | None = None, *, client: AuroraKanbanClient | None = None) -> dict[str, Any]:
    cli = client or AuroraKanbanClient()
    lanes_by_name = {str(l["name"]): l for l in cli.list_lanes() if l.get("name")}
    cards = cli.list_cards(status="ready", lane=lane, include_terminal=False, limit=200)
    held_rows: list[dict[str, Any]] = []
    for c in cards:
        ln = str(c.get("lane") or "default")
        meta = lanes_by_name.get(ln, {})
        if meta.get("paused") or (meta.get("require_human_approval") and not c.get("human_approved", True)):
            held_rows.append({
                "id": c["id"],
                "title": c.get("title") or "",
                "lane": ln,
                "created_at": _parse_iso_epoch_s(c.get("created_at")),
            })
    return {"cards": held_rows, "source": "aurora"}


def update_lane_from_plugin(lane: str, body: Mapping[str, Any], *, client: AuroraKanbanClient | None = None) -> dict[str, Any]:
    cli = client or AuroraKanbanClient()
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
    if payload:
        cli.upsert_lane(lane, payload)
    return get_lanes_view(client=cli)


def get_fleet(
    client: AuroraKanbanClient | None = None,
    *,
    profile: str = "default",
    ci: dict[str, Any] | None = None,
    me: str | None = None,
) -> dict[str, Any]:
    cli = client or AuroraKanbanClient()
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
