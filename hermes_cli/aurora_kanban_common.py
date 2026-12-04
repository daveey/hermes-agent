"""Leaf utilities shared across Aurora Kanban modules (no sibling ``aurora_kanban*`` imports)."""
from __future__ import annotations

from datetime import UTC, datetime
import hashlib
import json
import os
from typing import Any, Mapping, Optional
import uuid

from agent.delegation_context import is_dispatcher_owned_worker_context
from agent.redact import redact_sensitive_text
from agent.redact_structured import redact_structured
from hermes_cli import aurora_actionability_stamp as stamp

COMPLETION_MARK = "completion-sha256="
CHOICE_LABEL_MAX = 60
TERMINAL_STATUSES: frozenset[str] = frozenset({"done", "archived", "cancelled"})


def parse_iso_epoch_s(value: Any) -> int | None:
    if value is None or value == "":
        return None
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return int(value / 1000) if value > 10_000_000_000 else int(value)
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        try:
            dt = datetime.fromisoformat(text)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=UTC)
            return int(dt.timestamp())
        except ValueError:
            return None
    return None


def parse_iso_epoch_ms(value: Any) -> int | None:
    if value is None or value == "":
        return None
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return int(value) if value > 10_000_000_000 else int(value * 1000)
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        try:
            dt = datetime.fromisoformat(text)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=UTC)
            return int(dt.timestamp() * 1000)
        except ValueError:
            return None
    return None


def completion_digest(md: Mapping[str, Any]) -> str:
    canon = json.dumps(md, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(canon.encode("utf-8")).hexdigest()


def redact_text(value: Any) -> str:
    return redact_sensitive_text(str(value), force=True)


def redact_opt(value: Any) -> Optional[str]:
    if value is None:
        return None
    text = str(value).strip()
    return redact_text(text) if text else None


def redact_dict(data: Mapping[str, Any]) -> dict[str, Any]:
    redacted = redact_structured(dict(data))
    return dict(redacted) if isinstance(redacted, Mapping) else {}


def parse_human_request_arg(raw: Any) -> dict[str, Any] | None:
    """Normalize a ``human_request`` dict or JSON-object string; return ``None`` if absent/invalid."""
    if isinstance(raw, Mapping):
        out = dict(raw)
        return out if out else None
    if isinstance(raw, str):
        s = raw.strip()
        if s.startswith("{"):
            try:
                parsed = json.loads(s)
                if isinstance(parsed, dict) and parsed:
                    return parsed
            except (ValueError, TypeError):
                return None
    return None


def extract_choices_from_hr(explicit_choices: Any, hr: Mapping[str, Any] | None) -> list[dict[str, Any]]:
    """Return normalized choice dicts from explicit ``choices`` or ``human_request['choices']``."""
    raw: list[Any] = list(explicit_choices) if isinstance(explicit_choices, (list, tuple)) and explicit_choices else []
    if not raw and isinstance(hr, Mapping) and isinstance(hr.get("choices"), list):
        raw = list(hr["choices"])
    out: list[dict[str, Any]] = []
    seen: set[str] = set()
    for idx, ch in enumerate(raw):
        if isinstance(ch, Mapping):
            lbl = str(ch.get("label") or "").strip()
            val = str(ch.get("value") or ch.get("id") or (f"choice-{idx}" if lbl else "")).strip()
            if lbl and val and val not in seen:
                seen.add(val)
                entry: dict[str, Any] = {"id": str(ch.get("id") or val), "label": lbl, "value": val}
                for extra in ("explain", "recommended", "consequence"):
                    if extra in ch and ch[extra] is not None:
                        entry[extra] = ch[extra]
                out.append(entry)
        elif isinstance(ch, str) and ch.strip():
            s = ch.strip()
            if s not in seen:
                seen.add(s)
                out.append({"id": s, "label": s, "value": s})
    return out


def clamp_choice_label(raw: Any) -> str:
    text = str(raw or "").strip()
    if len(text) <= CHOICE_LABEL_MAX:
        return text
    return text[: CHOICE_LABEL_MAX - 1].rstrip() + "…"


def clamp_choice_list(items: Any) -> list[dict[str, Any]]:
    if not isinstance(items, (list, tuple)):
        return []
    out: list[dict[str, Any]] = []
    for item in items:
        if isinstance(item, Mapping):
            label = clamp_choice_label(item.get("label") or item.get("value") or "")
            value = str(item.get("value") if item.get("value") is not None else label).strip()
            if label and value:
                out.append({**dict(item), "label": label, "value": value})
        elif isinstance(item, str) and item.strip():
            clamped = clamp_choice_label(item)
            out.append({"label": clamped, "value": item.strip()})
    return out


def normalize_human_request_and_choices(
    raw_choices: Any,
    raw_hr: Any,
) -> tuple[list[dict[str, Any]], Optional[dict[str, Any]]]:
    hr: Optional[dict[str, Any]] = None
    if isinstance(raw_hr, Mapping):
        hr = dict(raw_hr)
        if "choices" in hr:
            hr["choices"] = clamp_choice_list(hr.get("choices"))
    elif isinstance(raw_hr, str) and raw_hr.strip():
        try:
            parsed = json.loads(raw_hr)
            if isinstance(parsed, dict):
                hr = parsed
                if "choices" in hr:
                    hr["choices"] = clamp_choice_list(hr.get("choices"))
        except ValueError:
            hr = None
    choices = clamp_choice_list(raw_choices)
    if not choices and hr and isinstance(hr.get("choices"), list):
        choices = list(hr["choices"])
    return choices, hr


def parse_uuid_pair(run_id: str, lease_token: str) -> tuple[str, str] | None:
    """Return canonical ``(run_id, lease_token)`` UUID strings when both parse as valid UUIDs."""
    if not run_id or not lease_token:
        return None
    try:
        return str(uuid.UUID(run_id)), str(uuid.UUID(lease_token))
    except (ValueError, AttributeError, TypeError):
        return None


def current_session_id(env: Mapping[str, str]) -> Optional[str]:
    if env is os.environ:
        from gateway.session_context import get_session_env

        return get_session_env("HERMES_SESSION_ID", "") or None
    return env.get("HERMES_SESSION_ID") or None


def env_task_id(env: Mapping[str, str]) -> str:
    if not is_dispatcher_owned_worker_context():
        return ""
    cp_card = env.get("HERMES_CONTROL_PLANE_CARD_ID")  # health: allow HX002 -- worker control-plane card id injected by worker daemon
    return (cp_card or env.get("HERMES_KANBAN_TASK") or "").strip()


def lease_creds(tid: str, default_tid: str, env: Mapping[str, str]) -> tuple[str, str]:
    """Return ``(run_id, lease_token)`` only when this worker owns the lease on ``tid``."""
    if not is_dispatcher_owned_worker_context():
        return "", ""
    run_id = str(env.get("HERMES_CONTROL_PLANE_RUN_ID") or "").strip()
    lease_token = str(env.get("HERMES_CONTROL_PLANE_LEASE_TOKEN") or "").strip()
    if run_id and lease_token and default_tid and tid == default_tid:
        return run_id, lease_token
    return "", ""


def run_fence(run_id: str, lease_token: str) -> dict[str, str]:
    if run_id and lease_token:
        cid_run, cid_tok = parse_uuid_pair(run_id, lease_token) or (run_id, lease_token)
        return {"expected_run_id": cid_run, "lease_token": cid_tok}
    return {}


def resolve_lease_fence(
    tid: str,
    default_tid: str,
    eff_env: Mapping[str, str],
) -> tuple[bool, str, str, tuple[str, str] | None]:
    run_id, lease_tok = lease_creds(tid, default_tid, eff_env)
    leased = bool(run_id and lease_tok)
    fence_pair = (parse_uuid_pair(run_id, lease_tok) or (run_id, lease_tok)) if leased else None
    return leased, run_id, lease_tok, fence_pair


def landed_wake_at(card: Mapping[str, Any]) -> Optional[int]:
    waits = card.get("waits")
    if isinstance(waits, (list, tuple)):
        active = [
            w_epoch
            for item in waits
            if isinstance(item, Mapping) and str(item.get("state") or "waiting").strip().lower() in ("", "waiting")
            for w_epoch in (stamp.epoch(item.get("wake_deadline_at") or item.get("deadline_at")),)
            if w_epoch is not None
        ]
        if active:
            return min(active)
    meta = card.get("metadata")
    wake = stamp.epoch(meta.get("scheduled_until")) if isinstance(meta, Mapping) else None
    return wake or stamp.epoch(card.get("scheduled_until"))


def stamp_landed(
    cli: Any,
    tid: str,
    res: Any,
    *,
    kind: str,
    actor: str,
    parents: bool = False,
    now: int | None = None,
) -> None:
    """Stamp the deadline for the status the write actually landed in (read from its reply)."""
    card = (res or {}).get("card") if isinstance(res, Mapping) else None
    status = card.get("status") if isinstance(card, Mapping) else None
    if isinstance(status, str) and isinstance(card, Mapping):
        expected_version = card.get("version")
        if type(expected_version) is not int or expected_version < 0:
            return
        wake_at = landed_wake_at(card) if status == "scheduled" else None
        parked_at = (
            (int(datetime.now(UTC).timestamp()) if now is None else int(now))
            if status == "scheduled"
            else stamp.epoch(card.get("blocked_at"))
        )
        if parked_at is not None:
            stamp.stamp(
                cli,
                tid,
                status,
                kind=kind,
                actor=actor,
                now=parked_at,
                wake_at=wake_at,
                parents=parents,
                expected_version=expected_version,
                extra={"scheduled_until": stamp.iso(wake_at)} if wake_at else None,
            )


def stamp_created(cli: Any, res: Any, *, actor: str, now: int | None = None) -> None:
    card = res.get("card") if isinstance(res, Mapping) else None
    if not isinstance(card, Mapping) or card.get("status") != "scheduled" or not card.get("id"):
        return
    meta = card.get("metadata") if isinstance(card.get("metadata"), Mapping) else {}
    if stamp.read(card, meta) is not None:
        return
    stamp_landed(cli, str(card["id"]), res, kind="created", actor=actor, now=now)


def create_stamp(
    status: str,
    parents: list[Any],
    actor_kind: str = "created",
    *,
    now: int | None = None,
) -> dict[str, Any]:
    landing = "blocked" if status == "blocked" or (parents and status in ("ready", "todo")) else status
    eff_now = int(datetime.now(UTC).timestamp()) if now is None else int(now)
    rec = stamp.policy(
        landing,
        kind=actor_kind,
        now=eff_now,
        parents=bool(parents) and status != "blocked",
    )
    return {stamp.KEY: rec} if rec else {}


def stamp_link(cli: Any, tid: str, res: Any, *, actor: str, now: int | None = None) -> None:
    card = (res or {}).get("card") if isinstance(res, Mapping) else None
    if not isinstance(card, Mapping) or card.get("status") != "blocked" or card.get("block_kind") != "dependency":
        return
    expected_version = card.get("version")
    if type(expected_version) is not int or expected_version < 0:
        return
    eff_now = int(datetime.now(UTC).timestamp()) if now is None else int(now)
    blocked_at = stamp.epoch(card.get("blocked_at"))
    if not blocked_at or blocked_at < eff_now - stamp.BLOCK_SLACK_S:
        return
    meta = card.get("metadata") if isinstance(card.get("metadata"), Mapping) else {}
    if stamp.read(card, meta) is not None:
        return
    stamp.stamp(
        cli,
        tid,
        "blocked",
        kind="linked",
        actor=actor,
        now=blocked_at,
        parents=True,
        expected_version=expected_version,
    )
