"""Aurora Kanban session-panel, wait/ETA, and sidebar annotation helpers.

Topical sibling of ``hermes_cli.aurora_kanban`` — re-exported from ``aurora_kanban``
for full backward compatibility.
"""
from __future__ import annotations

import json
import logging
import math
import os
from pathlib import Path
import re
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

_EXTERNAL_DOWN_HEALTH: frozenset[str] = frozenset({
    "down",
    "unreachable",
    "auth_failed",
    "probe_broken",
    "host_silent",
    "watch_missing",
})

_TASK_ID_RE = re.compile(r"\bt_[0-9a-f]{6,}\b", re.IGNORECASE)
_OWNER_REPO_PREFIX_RE = re.compile(r"^([\w.-]+/[\w.-]+?)(?:[#@:/]|$)")
_STALE_AWAITING_REASON_RE = re.compile(
    r"^(?:\[?Deferred\b|Quota exhausted across eligible models\b|Transient auth error\b)",
    re.IGNORECASE,
)


def _ak():
    from hermes_cli import aurora_kanban

    return aurora_kanban


_STRUCTURED_BRIEF_RE = re.compile(
    r"^[ \t]*(?:"
    r"#{1,6}[ \t]*(?:\*\*|__)?(?:situation|options?|recommend(?:ation|ed)?)(?:\*\*|__)?[ \t]*:?(?:\*\*|__)?[ \t]*$"
    r"|(?:\*\*|__)?(?:situation|options?|recommend(?:ation|ed)?)(?:\*\*|__)?[ \t]*:"
    r"|(?:[-*•]|\d+[.)])[ \t]+\S"
    r")",
    re.IGNORECASE | re.MULTILINE,
)
_SENTENCE_SPLIT_RE = re.compile(
    r"(?<!\be\.g\.)(?<!\bi\.e\.)(?<=[.!?])[ \t]+|\n+",
    re.IGNORECASE,
)
_ASK_IMPERATIVE_RE = re.compile(
    r"^(?:please\s+)?(?P<verb>confirm|decide|choose|approve|review|reply|provide|specify|clarify|tell|let\s+me\s+know|authorize|unblock|archive|retire)\b",
    re.IGNORECASE,
)
_ASK_CUE_RE = re.compile(
    r"^(?:need|decide|confirm|choose|approve|review|please|reply|provide|specify|clarify|tell|let\s+me\s+know|"
    r"authorize|unblock|archive|retire|should\s+we|do\s+you|would\s+you|can\s+you|could\s+you|human|you\s+must|"
    r"[A-Za-z0-9_-]+\s+owner\s+must|owner\s+must)\b",
    re.IGNORECASE,
)


def _format_extracted_why_human(sentence: str) -> str:
    """Format an extracted decision/ask sentence for ``brief._why_parts`` without awkward duplication."""
    s = sentence.strip()
    if re.match(r"^(?:only\s+you\s+can|tried\s*:)", s, re.IGNORECASE):
        return s
    m = _ASK_IMPERATIVE_RE.match(s)
    if m:
        rest = s[m.start("verb"):]
        if rest and not rest[:2].isupper():
            rest = rest[0].lower() + rest[1:]
        return f"Only you can: {rest}"
    return s


def _split_aurora_blocking_prose(q: str, *, has_choices: bool) -> tuple[str, str]:
    """Split unstructured Aurora blocking prose into ``(scope, why_human)`` without repeating the ask."""
    default_why = (
        "Only you can: choose an option below to unblock this card."
        if has_choices
        else "Only you can: review and unblock or rescope this card."
    )
    if not q:
        return "", default_why
    if _STRUCTURED_BRIEF_RE.search(q):
        return q, default_why
    sentences = [s.strip() for s in _SENTENCE_SPLIT_RE.split(q) if s.strip()]
    if len(sentences) < 2:
        return q, default_why
    ask_idx: int | None = None
    for idx in range(len(sentences) - 1, -1, -1):
        if re.search(r"\bonly\s+you\s+can\b", sentences[idx], re.IGNORECASE):
            ask_idx = idx
            break
    if ask_idx is None:
        for idx in range(len(sentences) - 1, -1, -1):
            s = sentences[idx]
            if s.endswith("?") or _ASK_CUE_RE.match(s):
                ask_idx = idx
                break
    if ask_idx is None:
        return q, default_why
    remaining = [s for i, s in enumerate(sentences) if i != ask_idx]
    if not remaining:
        return q, default_why
    return " ".join(remaining), _format_extracted_why_human(sentences[ask_idx])


def _aurora_panel_human_request(card: Mapping[str, Any]) -> dict[str, Any] | None:
    """Build a ``session-panel``-compatible ``human_request`` for a live Aurora red ask."""
    ak = _ak()
    status = str(card.get("status") or "")
    block_kind = str(card.get("block_kind") or "").strip().lower()
    if not card.get("red") or status not in ("blocked", "triage") or block_kind in ak._NONHUMAN_BLOCK_KINDS:
        return None
    q = str(card.get("blocking_question") or card.get("last_error") or "").strip()
    raw_title = str(card.get("title") or "").strip()
    title = raw_title or f"Card {card.get('id')} needs input"
    meta = card.get("metadata") if isinstance(card.get("metadata"), Mapping) else {}
    stored_hr = ak._parse_human_request_arg(meta.get("human_request"))
    if stored_hr is not None and any(
        str(stored_hr.get(k) or "").strip() for k in ("action", "scope", "why_human", "question")
    ):
        norm_choices = ak._extract_choices_from_hr(stored_hr.get("choices"), None) or ak._extract_choices_from_hr(
            card.get("blocking_choices"), None
        )
        hr_out: dict[str, Any] = dict(stored_hr)
        hr_out["action"] = str(stored_hr.get("action") or stored_hr.get("question") or q or title).strip()
        hr_out["question"] = str(stored_hr.get("question") or q or hr_out["action"]).strip()
        hr_out["kind"] = stored_hr.get("kind") or card.get("block_kind") or "human"
        hr_out["interaction"] = str(
            stored_hr.get("interaction") or ("approval" if 2 <= len(norm_choices) <= 6 else "reply")
        ).strip()
        if norm_choices:
            hr_out["choices"] = norm_choices
        return hr_out

    norm_choices = ak._extract_choices_from_hr(card.get("blocking_choices"), None)
    has_choices = 2 <= len(norm_choices) <= 6
    is_structured_prose = bool(q and _STRUCTURED_BRIEF_RE.search(q))
    parts = [s.strip() for s in _SENTENCE_SPLIT_RE.split(q) if s.strip()] if (q and not is_structured_prose) else []
    first_is_question = bool(parts and parts[0].endswith("?"))
    if first_is_question or (not raw_title and not is_structured_prose):
        raw_first = parts[0] if parts else title
        truncated = len(raw_first) > 200
        action = raw_first[:200].strip() or title[:200].strip()
        remainder = " ".join(parts[1:]) if len(parts) > 1 else ""
        if remainder and not truncated:
            scope_rem, why_human = _split_aurora_blocking_prose(remainder, has_choices=has_choices)
            scope = scope_rem or remainder
        else:
            scope_full, why_human = _split_aurora_blocking_prose(q, has_choices=has_choices) if truncated else _split_aurora_blocking_prose("", has_choices=has_choices)
            scope = (scope_full or q or title) if truncated else (q or title)
    elif raw_title:
        scope_text, why_human = _split_aurora_blocking_prose(q, has_choices=has_choices)
        action = raw_title[:200].strip()
        scope = scope_text or q or raw_title
    else:
        scope_text, why_human = _split_aurora_blocking_prose(q, has_choices=has_choices)
        action = title[:200].strip()
        scope = scope_text or q or title
    hr: dict[str, Any] = {
        "question": q or title,
        "kind": card.get("block_kind") or "human",
        "action": action,
        "why_human": why_human,
        "interaction": "approval" if has_choices else "reply",
        "scope": scope,
        "evidence": f"Aurora open ask on {card.get('id')}",
    }
    if has_choices:
        hr["choices"] = norm_choices
    return hr


def _aurora_wait_history_samples(kind: str, target: str) -> list[float]:
    """Read-only, 5-min cached historical CI/deploy wait durations (seconds) from Aurora control-plane."""
    ak = _ak()
    if kind not in ("ci", "deploy") or not target:
        return []
    now_m = time.monotonic()
    hit = ak._WAIT_HIST_CACHE.get(kind)
    if hit is None or (now_m - hit[0]) >= ak._WAIT_HIST_TTL_S:
        captured: dict[str, list[float]] = {}
        try:
            resp = ak.AuroraKanbanClient(timeout_s=2.0).get_wait_history(kind=kind)
            raw_samples = resp.get("samples") if isinstance(resp, Mapping) else None
            if isinstance(raw_samples, Mapping):
                for raw_tgt, raw_vals in raw_samples.items():
                    if not isinstance(raw_tgt, str) or not isinstance(raw_vals, list):
                        continue
                    vals = [float(v) for v in raw_vals if isinstance(v, (int, float)) and float(v) > 0]
                    if vals:
                        captured[raw_tgt] = vals
        except (ak.AuroraKanbanError, OSError, ValueError, TypeError):
            _log.debug("aurora_kanban: wait-history fetch failed for kind=%s", kind, exc_info=True)
            captured = {}
        ak._WAIT_HIST_CACHE[kind] = (now_m, captured)
        hit = ak._WAIT_HIST_CACHE[kind]
    return list(hit[1].get(target) or ())


def _aurora_waited_since(card: Mapping[str, Any], meta: Mapping[str, Any]) -> float | None:
    """Best epoch-second timestamp for when a scheduled/blocked Aurora card entered its current wait."""
    ak = _ak()
    for key in ("parked_at", "scheduled_at"):
        ts = ak._parse_iso_epoch_s(meta.get(key))
        if ts is not None:
            return ts
    blocked_ts = ak._parse_iso_epoch_s(card.get("blocked_at"))
    if blocked_ts is not None:
        return blocked_ts
    updated_ts = ak._parse_iso_epoch_s(card.get("updated_at"))
    wake_check_ts = ak._parse_iso_epoch_s(meta.get("last_wake_check_at"))
    # wake-runner updates `updated_at` every ~1-2m when recording `last_wake_check_at`; do not
    # reset the displayed wait duration to 0s on every probe tick.
    wake_bumped = (
        updated_ts is not None
        and wake_check_ts is not None
        and abs(updated_ts - wake_check_ts) <= 30.0
    )
    if wake_bumped:
        for cand in (meta.get("woken_at"), card.get("started_at"), card.get("created_at")):
            ts = ak._parse_iso_epoch_s(cand)
            if ts is not None:
                return ts
    return updated_ts or ak._parse_iso_epoch_s(card.get("started_at")) or ak._parse_iso_epoch_s(card.get("created_at"))


def _aurora_scheduled_until(
    card: Mapping[str, Any],
    meta: Mapping[str, Any],
    reason_text: str,
) -> tuple[float | None, str | None, str | None]:
    """Return ``(due_epoch_s, date_s, hhmm_s)`` for a card's scheduled deadline, if any."""
    ak = _ak()
    from hermes_cli.aurora_structural import extract_structured_card_wait

    sw = extract_structured_card_wait(card, meta)
    sw_deadline = sw.get("wake_deadline_at") if isinstance(sw, Mapping) else None
    for raw in (sw_deadline, card.get("scheduled_until"), meta.get("scheduled_until")):
        ts = ak._parse_iso_epoch_s(raw)
        if ts is not None:
            gm = time.gmtime(ts)
            return ts, time.strftime("%Y-%m-%d", gm), time.strftime("%H:%M", gm)
    m_until = ak._SCHEDULED_UNTIL_RE.search(reason_text)
    if m_until:
        date_s, hhmm_s, sec_s, tz_s = (
            m_until.group(1),
            m_until.group(2),
            m_until.group(3) or "00",
            m_until.group(4) or "Z",
        )
        due = ak._parse_iso_epoch_s(f"{date_s}T{hhmm_s}:{sec_s}{tz_s}")
        if due is not None:
            gm = time.gmtime(due)
            return due, time.strftime("%Y-%m-%d", gm), time.strftime("%H:%M", gm)
    return None, None, None


def _extract_repo_hint(ext_scope: str, ext_url: str, wait_repo: str = "", wait_target: str = "") -> str:
    ak = _ak()
    if wait_repo:
        return wait_repo
    if ext_scope:
        return ext_scope
    for candidate in (ext_url, wait_target):
        if not candidate:
            continue
        m_r = ak._GITHUB_URL_REPO_RE.search(candidate) or _OWNER_REPO_PREFIX_RE.match(candidate)
        if m_r:
            return m_r.group(1)
    return ""


def _build_ci_delivery_wait(
    *,
    adapter: str,
    job_raw: str,
    health_raw: str,
    ext_url: str,
    ext_scope: str,
    ext_detail: str,
    schedule_reason: str,
    wait_repo: str = "",
    wait_target: str = "",
    waited_since: float | None,
    observed_at: int | None,
) -> dict[str, Any]:
    ak = _ak()
    from hermes_cli import kanban_wait_info as _kwi

    repo = _extract_repo_hint(ext_scope, ext_url, wait_repo=wait_repo, wait_target=wait_target)
    ref = ext_url or wait_target or repo
    target = _kwi.wait_target("ci", repo or ref)
    samples = ak._aurora_wait_history_samples("ci", target)
    eta = _kwi.eta_fields("ci", waited_since, samples=samples, target=target)
    default_job = "running" if adapter else "unknown"
    job = job_raw if job_raw in ("queued", "running", "succeeded", "failed", "cancelled", "unknown") else default_job
    if job in ("succeeded", "failed", "cancelled"):
        job = "unknown"
    if health_raw in _EXTERNAL_DOWN_HEALTH:
        ext_state = "external_down"
    elif job in ("running", "queued"):
        ext_state = "external_running"
    else:
        ext_state = "external_unknown"
    url_val = ext_url if ext_url.startswith(("http://", "https://")) else (
        wait_target if wait_target.startswith(("http://", "https://")) else None
    )
    external = {
        "service": "GitHub Actions",
        "adapter": adapter or "github_pr_checks",
        "job": job,
        "health": health_raw,
        "reason": ext_detail or schedule_reason[:160],
        "url": url_val,
        "observed_at": observed_at,
        "next_due_at": None,
        "state": ext_state,
    }
    waiting_on = f"CI {ref}".strip()
    return {"wait_kind": "ci", "waited_since": waited_since, "eta": eta, "external": external, "waiting_on": waiting_on}


def _parse_card_awaiting(
    meta: Mapping[str, Any],
    card: Mapping[str, Any] | None = None,
) -> dict[str, Any] | None:
    from hermes_cli import kanban_wait_info as _kwi
    from hermes_cli.aurora_structural import _iter_active_card_waits, extract_card_clock_only

    eff_card = card or {}
    if extract_card_clock_only(eff_card, meta) or bool(meta.get("quota_failover")):
        return None
    for item in _iter_active_card_waits(eff_card):
        pred = item.get("predicate") if isinstance(item.get("predicate"), Mapping) else {}
        if "awaiting" in pred:
            raw_pred_aw = pred.get("awaiting")
            if raw_pred_aw is None:
                return None
            if isinstance(raw_pred_aw, Mapping) and not raw_pred_aw.get("why") and pred.get("awaiting_why"):
                raw_pred_aw = {**dict(raw_pred_aw), "why": str(pred["awaiting_why"])}
            awaited = _kwi.parse_awaiting(raw_pred_aw)
            if awaited and awaited["inferred"] and not (awaited["kind"] == "card" and awaited["ref"]):
                return None
            return awaited
    schedule_reason = str(meta.get("schedule_reason") or "").strip()
    if _STALE_AWAITING_REASON_RE.search(schedule_reason):
        return None
    raw_awaiting: Any = meta.get("awaiting")
    if schedule_reason.startswith("kanban_continue:"):
        cont = meta.get("continuation")
        raw_awaiting = cont.get("awaiting") if isinstance(cont, Mapping) else None
    awaited = _kwi.parse_awaiting(raw_awaiting)
    if awaited and awaited["inferred"] and not (awaited["kind"] == "card" and awaited["ref"]):
        return None
    return awaited


def _extract_card_wake_target(card_id: str, meta: Mapping[str, Any], card: Mapping[str, Any] | None = None) -> str:
    from hermes_cli.aurora_structural import extract_structured_card_wait

    sw = extract_structured_card_wait(card or {}, meta)
    if isinstance(sw, Mapping) and sw.get("kind") in ("card", "card_state", "card_comment"):
        sw_cid = str(sw.get("target_card_id") or sw.get("target") or "").strip()
        if sw_cid and sw_cid != card_id:
            return sw_cid
    wake_on_card = meta.get("wake_on_card") if isinstance(meta.get("wake_on_card"), Mapping) else {}
    woc_cid = str(wake_on_card.get("card_id") or "").strip()
    if woc_cid and woc_cid != card_id:
        return woc_cid
    awaited = _parse_card_awaiting(meta, card=card)
    if awaited and awaited["kind"] == "card":
        m_aw = _TASK_ID_RE.search(awaited["ref"])
        if m_aw and m_aw.group(0) != card_id:
            return m_aw.group(0)
    return ""


def _deploy_url_human_label(url: str, repo: str) -> str:
    if re.search(r"github\.com/[^/\s]+/[^/\s]+/pull/\d+", url):
        return ""
    repo_short = repo.rsplit("/", 1)[-1] if repo else ""
    m_wf = re.search(r"/actions/workflows/([^/?#]+)", url)
    if m_wf:
        wf = re.sub(r"\.ya?ml$", "", m_wf.group(1), flags=re.IGNORECASE)
        return f"{repo_short} {wf}".strip()
    m_gh = re.search(r"github\.com/[^/\s]+/([^/\s/#?]+)/([^/\s/#?]+)", url)
    if m_gh:
        return f"{m_gh.group(1)} {m_gh.group(2)}"
    return repo


def _format_deploy_waiting_on(ext_url: str, ext_scope: str, wait_repo: str = "", wait_target: str = "") -> str:
    repo = _extract_repo_hint(ext_scope, ext_url, wait_repo=wait_repo, wait_target=wait_target)
    primary_url = ext_url if ext_url.startswith(("http://", "https://")) else (
        wait_target if wait_target.startswith(("http://", "https://")) else ""
    )
    if primary_url:
        human = _deploy_url_human_label(primary_url, repo)
        return f"deploy {human} {primary_url}".strip() if human else f"deploy {primary_url}"
    ref = ext_url or ext_scope or wait_target or repo
    return f"deploy {ref or 'hub'}".strip()


def _build_deploy_delivery_wait(
    *,
    job_raw: str,
    health_raw: str,
    ext_url: str,
    ext_scope: str,
    ext_detail: str,
    schedule_reason: str,
    wait_repo: str = "",
    wait_target: str = "",
    waited_since: float | None,
    observed_at: int | None,
) -> dict[str, Any]:
    ak = _ak()
    from hermes_cli import kanban_wait_info as _kwi

    repo = _extract_repo_hint(ext_scope, ext_url, wait_repo=wait_repo, wait_target=wait_target)
    target = _kwi.wait_target("deploy", ext_scope or wait_target or repo or ext_url)
    samples = ak._aurora_wait_history_samples("deploy", target)
    eta = _kwi.eta_fields("deploy", waited_since, samples=samples, target=target)
    if job_raw in ("queued", "running"):
        job = job_raw
    elif job_raw == "" and re.search(r"\bqueued\b", f"{ext_detail} {schedule_reason}", re.IGNORECASE):
        job = "queued"
    else:
        job = "unknown"
    if health_raw in _EXTERNAL_DOWN_HEALTH:
        ext_state = "external_down"
    elif job in ("running", "queued"):
        ext_state = "external_running"
    else:
        ext_state = "external_unknown"
    url_val = ext_url if ext_url.startswith(("http://", "https://")) else (
        wait_target if wait_target.startswith(("http://", "https://")) else None
    )
    external = {
        "service": "deploy",
        "adapter": "deploy",
        "job": job,
        "health": health_raw,
        "reason": ext_detail or schedule_reason[:160],
        "url": url_val,
        "observed_at": observed_at,
        "next_due_at": None,
        "state": ext_state,
    }
    waiting_on = _format_deploy_waiting_on(ext_url, ext_scope, wait_repo=wait_repo, wait_target=wait_target)
    return {"wait_kind": "deploy", "waited_since": waited_since, "eta": eta, "external": external, "waiting_on": waiting_on}


def _aurora_delivery_wait(card: Mapping[str, Any]) -> dict[str, Any] | None:
    """Classify a scheduled Aurora card into a delivery wait (``ci`` / ``deploy`` / ``clock``) from structured state."""
    if str(card.get("status") or "") != "scheduled":
        return None
    ak = _ak()
    from hermes_cli import kanban_wait_info as _kwi
    from hermes_cli.aurora_structural import (
        CI_DELIVERY_WAIT_KINDS,
        DEPLOY_DELIVERY_WAIT_KINDS,
        extract_structured_card_wait,
    )

    meta = card.get("metadata") if isinstance(card.get("metadata"), Mapping) else {}
    ext_meta = meta.get("external_watch") if isinstance(meta.get("external_watch"), Mapping) else {}
    blocking_q = str(card.get("blocking_question") or "").strip()
    schedule_reason = str(meta.get("schedule_reason") or "").strip()
    reason_text = blocking_q or schedule_reason
    waited_since = _aurora_waited_since(card, meta)
    observed_at = ak._parse_iso_epoch_s(meta.get("last_wake_check_at")) or ak._parse_iso_epoch_s(card.get("updated_at"))

    adapter = str(ext_meta.get("adapter") or "").strip().lower()
    job_raw = str(ext_meta.get("job") or "").strip().lower()
    health_raw = str(ext_meta.get("service") or "ok").strip().lower() or "ok"
    ext_url = str(ext_meta.get("url") or "").strip()
    ext_scope = str(ext_meta.get("scope") or "").strip()
    ext_detail = str(ext_meta.get("detail") or "").strip()

    has_card_wake = bool(_extract_card_wake_target(str(card.get("id") or ""), meta, card=card))
    sw = extract_structured_card_wait(card, meta)
    sw_kind = str(sw.get("kind") or "") if isinstance(sw, Mapping) else ""
    sw_target = str(sw.get("target") or "") if isinstance(sw, Mapping) else ""
    sw_repo = str(sw.get("repo") or "") if isinstance(sw, Mapping) else ""
    sw_note = str(sw.get("note") or "") if isinstance(sw, Mapping) else ""
    if isinstance(sw, Mapping) and sw_kind == "github_pr_checks" and sw_repo and sw.get("pr_number") and not ext_url:
        ext_url = f"https://github.com/{sw_repo}/pull/{sw['pr_number']}"

    awaited = _parse_card_awaiting(meta, card=card)
    awaited_kind = awaited["kind"] if awaited else ""
    awaited_ref = awaited["ref"] if awaited else ""
    awaited_why = awaited["why"] if awaited else ""

    explicit_deploy = not has_card_wake and (
        adapter == "deploy"
        or (sw_kind in DEPLOY_DELIVERY_WAIT_KINDS and bool(sw_target or sw_repo))
        or (awaited_kind == "deploy" and bool(awaited_ref))
    )
    explicit_ci = not has_card_wake and not explicit_deploy and (
        adapter in ("github_pr_checks", "github_run")
        or (sw_kind in CI_DELIVERY_WAIT_KINDS and bool(sw_target or sw_repo))
        or (awaited_kind == "ci" and bool(awaited_ref))
    )

    # 1. CI wait (structured card_waits, metadata.wait, external_watch, or metadata.awaiting — never wake_check regex)
    if explicit_ci:
        eff_adapter = adapter or (sw_kind if sw_kind in ("github_pr_checks", "github_run") else "")
        return _build_ci_delivery_wait(
            adapter=eff_adapter,
            job_raw=job_raw,
            health_raw=health_raw,
            ext_url=ext_url or awaited_ref,
            ext_scope=ext_scope,
            ext_detail=ext_detail or sw_note or awaited_why,
            schedule_reason=schedule_reason,
            wait_repo=sw_repo,
            wait_target=sw_target or awaited_ref,
            waited_since=waited_since,
            observed_at=observed_at,
        )

    # 2. Deploy wait (structured card_waits, metadata.wait, external_watch, or metadata.awaiting — never wake_check regex)
    if explicit_deploy:
        return _build_deploy_delivery_wait(
            job_raw=job_raw,
            health_raw=health_raw,
            ext_url=ext_url or awaited_ref,
            ext_scope=ext_scope,
            ext_detail=ext_detail or sw_note or awaited_why,
            schedule_reason=schedule_reason,
            wait_repo=sw_repo,
            wait_target=sw_target or awaited_ref,
            waited_since=waited_since,
            observed_at=observed_at,
        )

    # 3. Clock wait (`scheduled_until`, `card_waits.wake_deadline_at`, or `SCHEDULED_UNTIL=...`)
    due, date_s, hhmm_s = _aurora_scheduled_until(card, meta, reason_text)
    if due is not None and not has_card_wake:
        eta = _kwi.eta_fields("clock", waited_since, wake_at=due)
        external = {
            "service": "timer",
            "adapter": "clock",
            "job": "unknown",
            "health": "ok",
            "reason": str(eta.get("estimate_source") or ""),
            "url": None,
            "observed_at": None,
            "next_due_at": None,
            "state": "scheduled",
        }
        return {
            "wait_kind": "clock",
            "waited_since": waited_since,
            "due": due,
            "date_s": date_s,
            "hhmm_s": hhmm_s,
            "eta": eta,
            "external": external,
            "waiting_on": f"the clock until {date_s} {hhmm_s} UTC",
        }

    return None


def _panel_wait_base(waiting_on: str, waiting_since: float | None, **extra: Any) -> dict[str, Any]:
    w: dict[str, Any] = {"wait_state": "waiting", "waiting_on": waiting_on}
    if waiting_since is not None:
        w["waiting_since"] = waiting_since
    w.update(extra)
    return w


def _panel_card_wake_wait(
    card: Mapping[str, Any],
    meta: Mapping[str, Any],
    *,
    reason_text: str,
    waiting_since: float | None,
) -> dict[str, Any] | None:
    ak = _ak()
    from hermes_cli.aurora_structural import extract_structured_card_wait

    target_cid = _extract_card_wake_target(str(card.get("id") or ""), meta, card=card)
    if not target_cid:
        return None
    sw = extract_structured_card_wait(card, meta)
    sw_note = str(sw.get("note") or "") if isinstance(sw, Mapping) else ""
    awaited = _parse_card_awaiting(meta, card=card)
    awaited_why = sw_note or (awaited["why"] if (awaited and awaited["kind"] == "card") else "")
    extra: dict[str, Any] = {"watching": [target_cid], "next_actor": f"card {target_cid}"}
    due, _d, _h = _aurora_scheduled_until(card, meta, reason_text)
    prereq = awaited_why or ak._SCHEDULED_UNTIL_RE.sub("", reason_text).strip(" —-:\n\t")
    if prereq and (awaited_why or due is not None):
        extra["prerequisite"] = prereq[:200]
    if due is not None:
        extra.setdefault("prerequisite", f"waiting on {target_cid}")
        extra["backstop_at"] = due
    return _panel_wait_base(f"producer card {target_cid}", waiting_since, **extra)


def _panel_pr_wake_wait(
    card: Mapping[str, Any],
    meta: Mapping[str, Any],
    *,
    waiting_since: float | None,
) -> dict[str, Any] | None:
    from hermes_cli.aurora_structural import extract_structured_card_wait

    sw = extract_structured_card_wait(card, meta)
    if not isinstance(sw, Mapping):
        return None
    pr_num = sw.get("pr_number")
    repo = str(sw.get("repo") or "").strip()
    if pr_num is None:
        return None
    url = f"https://github.com/{repo}/pull/{pr_num}" if repo else ""
    ext_meta = meta.get("external_watch") if isinstance(meta.get("external_watch"), Mapping) else {}
    job_word = str(ext_meta.get("job") or "").strip()
    external: dict[str, Any] = {"job": "open" if not job_word or job_word == "unknown" else job_word}
    if url:
        external["url"] = url
    return _panel_wait_base(f"PR #{pr_num} {url}".strip(), waiting_since, external=external)


def _panel_clock_wait(
    card: Mapping[str, Any],
    meta: Mapping[str, Any],
    *,
    has_wake_check: bool,
    reason_text: str,
    waiting_since: float | None,
) -> dict[str, Any] | None:
    ak = _ak()
    from hermes_cli.aurora_structural import extract_card_clock_only

    due, date_s, hhmm_s = _aurora_scheduled_until(card, meta, reason_text)
    if due is None or not date_s or not hhmm_s:
        return None
    prereq = ak._SCHEDULED_UNTIL_RE.sub("", reason_text).strip(" —-:\n\t")
    first_part = re.split(r"(?<=[.!?])\s+|\n+", prereq, maxsplit=1)[0].strip() if prereq else ""
    prereq_short = (first_part or prereq or "scheduled check")[:200]
    is_clock_only = extract_card_clock_only(card, meta) or bool(re.search(r"\bclock[- ]only\b", prereq, re.IGNORECASE))
    next_actor, is_backstop = "the clock", False
    if not is_clock_only:
        if re.search(r"\bmerge\s+queue\b|\btrain\b", prereq, re.IGNORECASE):
            next_actor, is_backstop = "merge queue", True
        elif re.search(r"\bCI\b|\bPR\s*#\d+", prereq):
            next_actor, is_backstop = "CI", True
        elif has_wake_check:
            next_actor, is_backstop = "wake check", True

    from hermes_cli import kanban_wait_info as _kwi

    clock_eta = _kwi.eta_fields("clock", waiting_since, wake_at=due)
    clock_fields: dict[str, Any] = {
        "prerequisite": prereq_short,
        "next_actor": next_actor,
        "wait_kind": "clock",
        "waited_since": clock_eta.get("waited_since"),
        "expected_s": clock_eta.get("expected_s"),
        "estimate_source": clock_eta.get("estimate_source"),
    }
    if is_backstop:
        clock_fields["backstop_at"] = due
    return _panel_wait_base(f"the clock until {date_s} {hhmm_s} UTC", waiting_since, **clock_fields)


def _aurora_wait_for_panel(card: Mapping[str, Any]) -> dict[str, Any] | None:
    """Translate Aurora's structured ``waits`` / ``metadata`` wait fields into ``session-panel`` ``wait`` shape."""
    ak = _ak()
    from hermes_cli.aurora_structural import extract_card_wake_check, extract_structured_card_wait

    status = str(card.get("status") or "")
    if status not in ("blocked", "scheduled", "triage"):
        return None
    meta = card.get("metadata") if isinstance(card.get("metadata"), Mapping) else {}
    block_kind = str(card.get("block_kind") or "").strip().lower()
    waiting_since = _aurora_waited_since(card, meta)

    if card.get("red") and status in ("blocked", "triage") and block_kind not in ak._NONHUMAN_BLOCK_KINDS:
        out: dict[str, Any] = {"wait_state": "human"}
        if waiting_since is not None:
            out["waiting_since"] = waiting_since
        return out

    blocking_q = str(card.get("blocking_question") or "").strip()
    schedule_reason = str(meta.get("schedule_reason") or "").strip()
    has_wake_check = bool(extract_card_wake_check(card, meta))
    reason_text = blocking_q or schedule_reason

    # 0. Delivery waits (CI / deploy) carry structured ETA + external state
    delivery = ak._aurora_delivery_wait(card)
    if delivery is not None and delivery["wait_kind"] in ("ci", "deploy"):
        eta = delivery["eta"]
        ext = delivery["external"]
        ext_state = str(ext.get("state") or "")
        sw = extract_structured_card_wait(card, meta)
        sw_note = str(sw.get("note") or "") if isinstance(sw, Mapping) else ""
        awaited = _parse_card_awaiting(meta, card=card)
        prereq = (sw_note or (awaited["why"] if awaited and awaited["why"] else schedule_reason))[:200]
        return _panel_wait_base(
            delivery["waiting_on"],
            waiting_since,
            **({"wait_state": ext_state} if ext_state in ("external_running", "external_unknown", "external_down") else {}),
            wait_kind=delivery["wait_kind"],
            waited_since=eta.get("waited_since"),
            expected_s=eta.get("expected_s"),
            estimate_source=eta.get("estimate_source"),
            external=ext,
            **({"prerequisite": prereq} if prereq else {}),
            next_actor="CI" if delivery["wait_kind"] == "ci" else "deploy",
        )

    # 1. Explicit card wake, 2. Structured PR wait, 3. Canonical clock wait/backstop
    for matched in (
        _panel_card_wake_wait(card, meta, reason_text=reason_text, waiting_since=waiting_since),
        _panel_pr_wake_wait(card, meta, waiting_since=waiting_since),
        _panel_clock_wait(card, meta, has_wake_check=has_wake_check, reason_text=reason_text, waiting_since=waiting_since),
    ):
        if matched is not None:
            return matched

    # 4. Dependency block text naming a card id
    if block_kind == "dependency" and reason_text:
        m_cid = ak._CARD_ID_RE.search(reason_text)
        if m_cid and m_cid.group(0) != str(card.get("id") or ""):
            return _panel_wait_base(f"producer card {m_cid.group(0)}", waiting_since)

    # 5. Structured named_probe / external target or explicit reason (never raw wake_check shell command)
    sw = extract_structured_card_wait(card, meta)
    sw_label = ""
    if isinstance(sw, Mapping):
        sw_label = str(sw.get("note") or sw.get("target") or sw.get("probe_name") or "").strip()
    fallback = reason_text or sw_label
    if fallback:
        first_part = re.split(r"(?<=[.!?])\s+|\n+", fallback, maxsplit=1)[0].strip() or fallback
        return _panel_wait_base(first_part[:200], waiting_since)
    return None


def _enrich_panel_task(
    card: Mapping[str, Any],
    translated: dict[str, Any],
    *,
    gateway: str,
    profile: str,
) -> dict[str, Any]:
    """Attach owner coordinates, structured wait, and panel-compatible human_request onto a translated task."""
    ak = _ak()
    translated["gateway"] = gateway
    translated["home_gateway"] = gateway
    translated["profile"] = profile
    wait = ak._aurora_wait_for_panel(card)
    if wait is not None:
        translated["wait"] = wait
    hr = ak._aurora_panel_human_request(card)
    if hr is not None:
        translated["human_request"] = hr
    elif str(card.get("block_kind") or "").strip().lower() in ak._NONHUMAN_BLOCK_KINDS:
        translated["human_request"] = None
    if translated.get("status") == "running" and not translated.get("execution_observations"):
        _attach_running_observation(translated, gateway=gateway, profile=profile)
    elif (
        translated.get("status") == "ready"
        and translated.get("current_run_id") is None
        and not translated.get("execution_observations")
        and isinstance(card.get("admission_hold"), Mapping)
    ):
        _attach_ready_admission_observation(card, translated, gateway=gateway, profile=profile)
    return translated


_ADMISSION_MAX_FUTURE_SKEW_S = 120.0


def _parse_admission_epoch(value: Any) -> float | None:
    """Parse finite nonnegative epoch seconds (rejecting bools/huge ints), or return None."""
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (int, float)):
        if isinstance(value, float) and not math.isfinite(value):
            return None
        if not (0 <= value <= 8.64e12):
            return None
        return float(value)
    if isinstance(value, str):
        raw = value.strip()
        if not raw:
            return None
        try:
            ts = float(raw)
        except (ValueError, OverflowError):
            return None
        return ts if (math.isfinite(ts) and 0.0 <= ts <= 8.64e12) else None
    return None


def _attach_ready_admission_observation(
    card: Mapping[str, Any],
    translated: dict[str, Any],
    *,
    gateway: str,
    profile: str,
) -> None:
    """Attach a schema-valid v1 non-running observation from Aurora CP ``admission_hold``."""
    hold = card.get("admission_hold")
    if not isinstance(hold, Mapping):
        return
    try:
        from hermes_cli.execution_observations import WHITESPACE as _obs_ws
    except ImportError:
        _obs_ws = None

    def _clean(val: Any) -> str:
        if not isinstance(val, str):
            return ""
        return val.strip(_obs_ws) if _obs_ws is not None else val.strip()

    def _is_ident(val: Any) -> bool:
        return isinstance(val, str) and bool(val) and val == _clean(val)

    if not _is_ident(gateway) or not _is_ident(profile):
        return

    code = _clean(hold.get("code"))
    family = _clean(hold.get("family"))
    disposition = _clean(hold.get("disposition"))
    actor = _clean(hold.get("actor"))
    summary = _clean(hold.get("summary"))
    next_action = _clean(hold.get("next_action"))
    if (
        not code
        or not family
        or disposition not in ("waiting", "blocked")
        or not actor
        or not summary
        or not next_action
    ):
        return

    cid = _clean(translated.get("id"))
    if not cid:
        return
    board = _clean(translated.get("board") or translated.get("lane")) or "default"

    now_s = time.time()
    raw_obs_at = _parse_admission_epoch(hold.get("observed_at"))
    if raw_obs_at is None:
        return

    if "valid_until" not in hold:
        raw_valid_until = raw_obs_at + 180.0
    else:
        raw_valid_until = _parse_admission_epoch(hold.get("valid_until"))
        if raw_valid_until is None:
            return

    # Reject inverted producer clocks before any future-skew clamping.
    if raw_valid_until < raw_obs_at:
        return

    ttl_s = min(raw_valid_until - raw_obs_at, 180.0)
    if raw_obs_at > now_s:
        if (raw_obs_at - now_s) > _ADMISSION_MAX_FUTURE_SKEW_S:
            return
        obs_at = now_s
        valid_until = now_s + ttl_s
    else:
        obs_at = raw_obs_at
        valid_until = raw_obs_at + ttl_s

    src_rev = _clean(hold.get("source_revision")) or f"aurora/cp/admission/{cid}/{int(obs_at)}"
    ev_ref = _clean(hold.get("evidence_ref")) or f"aurora/cp/admission/{cid}/{code}"
    if "freshness" not in hold:
        freshness = "current"
    else:
        freshness = _clean(hold.get("freshness")) or "unknown"
    observer = _clean(hold.get("observer")) or gateway
    scope = _clean(hold.get("scope")) or "task"

    reason: dict[str, Any] = {
        "code": code,
        "family": family,
        "disposition": disposition,
        "actor": actor,
        "summary": summary,
        "next_action": next_action,
        "freshness": freshness,
        "observed_at": obs_at,
        "valid_until": valid_until,
        "observer": observer,
        "scope": scope,
        "source_revision": src_rev,
        "evidence_ref": ev_ref,
    }
    translated["execution_observations"] = [
        {
            "version": 1,
            "identity": {
                "kind": "card",
                "work_id": cid,
                "gateway": gateway,
                "profile": profile,
                "board": board,
            },
            "owner": {
                "gateway": gateway,
                "profile": profile,
                "session": str(translated.get("session_id") or translated.get("session") or ""),
            },
            "state": "unknown",
            "source": "kanban.card",
            "source_revision": src_rev,
            "evidence_refs": [ev_ref],
            "observed_at": obs_at,
            "valid_until": valid_until,
            "non_running_reason": reason,
        }
    ]


def _attach_running_observation(
    translated: dict[str, Any],
    *,
    gateway: str,
    profile: str,
) -> None:
    try:
        from hermes_cli.execution_observations import project as _project_obs

        now_s = time.time()
        obs_at = float(
            translated.get("activity_at")
            or translated.get("updated_at")
            or translated.get("current_run_started_at")
            or now_s
        )
        lease_exp_ms = translated.get("lease_expires")
        valid_until = (
            float(lease_exp_ms) / 1000.0
            if isinstance(lease_exp_ms, (int, float)) and lease_exp_ms > 0
            else obs_at + 180.0
        )
        if valid_until <= obs_at:
            valid_until = obs_at + 180.0
        cid = str(translated.get("id") or "")
        rev = f"aurora/{cid}/updated_at/{int(obs_at)}"
        obs = _project_obs(
            {
                "version": 1,
                "identity": {
                    "kind": "card",
                    "work_id": cid,
                    "gateway": gateway,
                    "profile": profile,
                    "board": str(translated.get("board") or "default"),
                    **({"run_id": str(translated["current_run_id"])} if translated.get("current_run_id") else {}),
                },
                "owner": {
                    "gateway": gateway,
                    "profile": profile,
                    "session": str(translated.get("session_id") or translated.get("session") or ""),
                },
                "state": "running",
                "source": "kanban.card",
                "source_revision": rev,
                "evidence_refs": [rev],
                "observed_at": obs_at,
                "valid_until": valid_until,
                "last_activity": obs_at,
                "last_activity_kind": "heartbeat",
                "last_progress": None,
                "last_progress_kind": None,
                "last_progress_ref": None,
                "wait": None,
            },
            now=obs_at,
            source_class="sidebar",
        )
        translated["execution_observations"] = [obs]
    except (ImportError, OSError, ValueError, TypeError, KeyError):
        _log.debug("aurora_kanban: execution_observations projection skipped", exc_info=True)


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


def _hydrate_panel_upstream(
    rows: list[dict[str, Any]],
    raw_by_id: dict[str, Mapping[str, Any]],
    *,
    cli: AuroraKanbanClient,
    gw: str,
    prof: str,
) -> None:
    ak = _ak()
    parent_cache: dict[str, Mapping[str, Any] | None] = {}

    def _get_parent_card(pid: str) -> Mapping[str, Any] | None:
        if pid in raw_by_id:
            return raw_by_id[pid]
        if pid in parent_cache:
            return parent_cache[pid]
        scope_fn = getattr(cli, "_cache_scope", None)
        link_404_key = (scope_fn(), pid) if callable(scope_fn) else None
        if link_404_key is not None and ak.poller_reads_active():
            neg_hit, _ = ak._PANEL_LINK_404_CACHE.get(link_404_key)
            if neg_hit:
                parent_cache[pid] = None
                return None
        gen_link_404 = ak._PANEL_LINK_404_CACHE.generation()
        try:
            res = cli.get_card(pid)
            pcard = res.get("card") if isinstance(res, Mapping) else None
            parent_cache[pid] = pcard if isinstance(pcard, Mapping) and pcard.get("id") else None
        except ak.AuroraKanbanError as exc:
            if exc.status == 404 and link_404_key is not None and ak.poller_reads_active():
                ak._PANEL_LINK_404_CACHE.put(
                    link_404_key, True, ttl_s=ak._PANEL_LINK_404_TTL_S, expected_gen=gen_link_404
                )
            _log.debug("aurora_kanban: parent card %s fetch failed", pid, exc_info=True)
            parent_cache[pid] = None
        except (OSError, ValueError, TypeError):
            _log.debug("aurora_kanban: parent card %s fetch failed", pid, exc_info=True)
            parent_cache[pid] = None
        return parent_cache[pid]

    for row in rows:
        if row.get("status") in ak.TERMINAL_STATUSES or int(row.get("unmet_dependencies") or 0) <= 0:
            continue
        cid = str(row["id"])
        raw_card = raw_by_id.get(cid)
        unmet_ids = raw_card.get("unmet_dependency_ids") if isinstance(raw_card, Mapping) else None
        if isinstance(unmet_ids, list):
            deps: Any = unmet_ids
        else:
            try:
                detail_raw = cli.get_card(cid)
            except (ak.AuroraKanbanError, OSError, ValueError, TypeError):
                _log.debug("aurora_kanban: card detail fetch failed for %s", cid, exc_info=True)
                continue
            deps = detail_raw.get("dependencies") if isinstance(detail_raw, Mapping) else None
        if not isinstance(deps, list) or not deps:
            continue
        for pid in deps:
            if not isinstance(pid, str) or not pid or pid == cid:
                continue
            pcard = _get_parent_card(pid)
            if pcard is not None and str(pcard.get("status") or "") in ak.TERMINAL_STATUSES:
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
                obs = row.get("execution_observations")
                if isinstance(obs, list) and all(
                    isinstance(o, Mapping) and o.get("state") == "unknown" and "non_running_reason" in o
                    for o in obs
                ):
                    row.pop("execution_observations", None)
            break


@poller_read_scope
def session_tasks_for_panel(
    session_ids: list[str] | tuple[str, ...],
    statuses: list[str] | tuple[str, ...] | None = None,
    *,
    client: AuroraKanbanClient | None = None,
) -> list[dict[str, Any]]:
    """Return Aurora-owned cards for ``session-panel`` ``CoreReaders._session_tasks`` (zero SQLite)."""
    ak = _ak()
    cli = client or ak.AuroraKanbanClient()
    gw, prof = ak._resolve_gateway_profile()
    want_statuses = set(statuses) if statuses else None
    include_terminal = bool(want_statuses is None or (want_statuses & ak.TERMINAL_STATUSES))
    seen: set[str] = set()
    raw_by_id: dict[str, Mapping[str, Any]] = {}
    rows: list[dict[str, Any]] = []
    unique_sids = list(dict.fromkeys(str(s).strip() for s in session_ids if str(s).strip()))
    if not unique_sids:
        return rows

    cards_by_sid: dict[str, list[Mapping[str, Any]]] | None = None
    if not include_terminal and (len(unique_sids) > 1 or client is None):
        # Collapse per-session open-card queries into one shared cached open-board
        # read when the open board fits within one page (< 500 cards).
        open_cards = ak._cached_open_cards(cli) if client is None else cli.list_cards(include_terminal=False, limit=500)
        if len(open_cards) < 500:
            sid_set = set(unique_sids)
            cards_by_sid = {sid: [] for sid in unique_sids}
            for card in open_cards:
                cid = str(card.get("id") or "")
                if cid:
                    raw_by_id[cid] = card
                owner = str(card.get("owning_session_id") or "").strip()
                if owner in sid_set:
                    cards_by_sid[owner].append(card)

    for sid in unique_sids:
        cards = (
            cards_by_sid[sid]
            if cards_by_sid is not None
            else cli.list_cards(owning_session_id=sid, include_terminal=include_terminal, limit=200)
        )
        for card in cards:
            cid = str(card.get("id") or "")
            if not cid or cid in seen:
                continue
            raw_by_id[cid] = card
            st = str(card.get("status") or "todo")
            if want_statuses is not None and st not in want_statuses:
                continue
            seen.add(cid)
            t = ak.translate_card(card)
            board = str(card.get("lane") or "default")
            t["board"] = board
            t["key"] = f"{board}/{cid}"
            t["via"] = "session_id"
            t["session"] = sid
            t["source"] = "aurora"
            _enrich_panel_task(card, t, gateway=gw, profile=prof)
            rows.append(t)

    _hydrate_panel_upstream(rows, raw_by_id, cli=cli, gw=gw, prof=prof)
    return rows


@poller_read_scope
def session_card_detail_for_panel(
    card_id: str,
    *,
    board: str = "default",
    client: AuroraKanbanClient | None = None,
) -> dict[str, Any] | None:
    """Return slim ``{detail, board}`` dict for ``session-panel`` ``CoreReaders._card`` (zero SQLite)."""
    ak = _ak()
    cli = client or ak.AuroraKanbanClient()
    gw, prof = ak._resolve_gateway_profile()
    try:
        raw = cli.get_card(card_id)
    except ak.AuroraKanbanError as exc:
        if exc.status == 404:
            return None
        raise
    card = raw.get("card") if isinstance(raw, Mapping) else None
    if not isinstance(card, Mapping) or not card.get("id"):
        return None
    runs_raw = raw.get("runs") or []
    comments_raw = raw.get("comments") or []
    deps = [d for d in (raw.get("dependencies") or ()) if isinstance(d, str) and d]
    task_d = ak.translate_card(ak.enrich_card_active_run(card, runs_raw))
    lane = str(task_d.get("lane") or board or "default")
    task_d["board"] = lane
    _enrich_panel_task(card, task_d, gateway=gw, profile=prof)

    # Hydrate direct dependency parents plus any wake_on_card target so `wait_target`
    # and `wait_parents` can resolve titles, statuses, and two-hop wait chains.
    link_ids: list[str] = list(deps)
    meta = card.get("metadata") if isinstance(card.get("metadata"), Mapping) else {}
    wake_cid = _extract_card_wake_target(card_id, meta, card=card)
    if wake_cid and wake_cid not in link_ids:
        link_ids.append(wake_cid)

    link_tasks: list[dict[str, Any]] = []
    for lid in link_ids[:8]:
        scope_fn = getattr(cli, "_cache_scope", None)
        link_404_key = (scope_fn(), lid) if callable(scope_fn) else None
        if link_404_key is not None and ak.poller_reads_active():
            neg_hit, _ = ak._PANEL_LINK_404_CACHE.get(link_404_key)
            if neg_hit:
                continue
        gen_link_404 = ak._PANEL_LINK_404_CACHE.generation()
        try:
            lraw = cli.get_card(lid)
        except ak.AuroraKanbanError as exc:
            if exc.status == 404 and link_404_key is not None and ak.poller_reads_active():
                ak._PANEL_LINK_404_CACHE.put(
                    link_404_key, True, ttl_s=ak._PANEL_LINK_404_TTL_S, expected_gen=gen_link_404
                )
            _log.debug("aurora_kanban: linked card %s fetch failed", lid, exc_info=True)
            continue
        except (OSError, ValueError, TypeError):
            _log.debug("aurora_kanban: linked card %s fetch failed", lid, exc_info=True)
            continue
        lcard = lraw.get("card") if isinstance(lraw, Mapping) else None
        if not isinstance(lcard, Mapping) or not lcard.get("id"):
            continue
        lt = ak.translate_card(ak.enrich_card_active_run(lcard, lraw.get("runs")))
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
            "started_at": ak._parse_iso_epoch_s(r.get("started_at")),
            "ended_at": ak._parse_iso_epoch_s(r.get("ended_at")),
            "last_heartbeat_at": ak._parse_iso_epoch_s(r.get("last_heartbeat_at")),
        }
        for r in runs_raw
    ]
    comments_out = [
        {
            "id": c.get("id"),
            "task_id": card_id,
            "author": c.get("author") or "user",
            "body": c.get("body") or "",
            "created_at": ak._parse_iso_epoch_s(c.get("created_at")),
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
    if task_d.get("queue_reason"):
        slim_detail["queue_note"] = task_d["queue_reason"]
    return {"detail": slim_detail, "board": lane}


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
    target_cid = _extract_card_wake_target(cid, meta, card=card)
    prod = cards_by_id.get(target_cid) if target_cid else None
    if prod and prod.get("status") in ("running", "review"):
        since = _aurora_waited_since(card, meta)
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


def _is_parked_active_card(card: Mapping[str, Any]) -> bool:
    """True when a non-human-ask open card is parked (neither running nor claimable)."""
    status = str(card.get("status") or "")
    if status in ("scheduled", "triage", "todo", "blocked"):
        return True
    if status == "ready" and int(card.get("unmet_dependencies") or 0) > 0:
        return True
    return False


def _stamp_queued_card_observations(
    row: dict[str, Any],
    queued_cards: list[dict[str, Any]],
    *,
    now: float,
    gw: str,
    prof: str,
) -> None:
    """Stamp v1 queued ``execution_observations`` for claimable ready cards on a session row."""
    existing = row.get("execution_observations")
    non_card_obs = [
        o for o in (existing if isinstance(existing, list) else ())
        if not (isinstance(o, Mapping) and isinstance(o.get("identity"), Mapping) and o["identity"].get("kind") == "card")
    ]
    if not queued_cards:
        if non_card_obs:
            row["execution_observations"] = non_card_obs
        else:
            row.pop("execution_observations", None)
        return

    ak = _ak()
    card_obs: list[dict[str, Any]] = []
    try:
        from hermes_cli.execution_observations import project as _project_obs

        session_id = str(row.get("id") or "")
        for c in queued_cards:
            cid = str(c.get("id") or "")
            if not cid:
                continue
            obs_at = min(ak._parse_iso_epoch_s(c.get("updated_at")) or now, now)
            rev = f"aurora/{cid}/ready/{int(obs_at)}"
            card_obs.append(
                _project_obs(
                    {
                        "version": 1,
                        "identity": {
                            "kind": "card",
                            "work_id": cid,
                            "gateway": gw,
                            "profile": prof,
                            "board": ak._card_board_slug(c),
                            "generation": max(1, int(c.get("run_count") or 0) + 1),
                        },
                        "owner": {
                            "gateway": gw,
                            "profile": prof,
                            "session": session_id,
                        },
                        "state": "queued",
                        "source": "kanban.card",
                        "source_revision": rev,
                        "evidence_refs": [rev],
                        "observed_at": now,
                        "valid_until": now + 180.0,
                        "last_activity": obs_at,
                        "last_activity_kind": "heartbeat",
                        "last_progress": None,
                        "last_progress_kind": None,
                        "last_progress_ref": None,
                        "wait": None,
                    },
                    now=now,
                    source_class="sidebar",
                )
            )
    except (ImportError, OSError, ValueError, TypeError, KeyError):
        _log.debug("aurora_kanban: queued execution_observations projection skipped", exc_info=True)

    merged = non_card_obs + card_obs
    if merged:
        row["execution_observations"] = merged
    else:
        row.pop("execution_observations", None)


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
    running_cards = [c for c in owned if c.get("status") == "running"]
    blocked_cards = [c for c in owned if ak._is_human_ask_card(c)]
    active_cards = [c for c in owned if not ak._is_human_ask_card(c)]
    parked_cards = [c for c in active_cards if _is_parked_active_card(c)]
    queued_cards = [
        c for c in active_cards
        if c.get("status") == "ready" and int(c.get("unmet_dependencies") or 0) == 0
    ]
    waiting_ids = sorted(str(c["id"]) for c in owned if c.get("id"))

    if active_cards:
        row["kanban_active"] = len(active_cards)
        row["kanban_parked"] = len(parked_cards)
    else:
        row.pop("kanban_active", None)
        row.pop("kanban_parked", None)

    if waiting_ids:
        row["kanban_waiting_on"] = waiting_ids[:50]
    else:
        row.pop("kanban_waiting_on", None)

    _stamp_queued_card_observations(row, queued_cards, now=now, gw=gw, prof=prof)

    if running_cards:
        row["kanban_running"] = len(running_cards)
    else:
        row.pop("kanban_running", None)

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
    cards = ak._cached_open_cards(cli) if client is None else cli.list_cards(include_terminal=False, limit=500)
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
