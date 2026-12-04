"""Typed structural holds, waits, dependencies, and structured wait validation for Aurora Kanban (v1).

Implements:
  - Strict write-time ``wait`` normalization & HTTP 400 validation (no ``wake_check`` regex inference)
  - Structured ``wait`` reader extraction from ``card.waits`` and ``metadata.wait``
  - Structural human-ask validation for retiring unstructured worker ``kanban_block`` asks
  - First-class tool dispatchers: ``kanban_ask_human``, ``kanban_wait``, ``kanban_depend_on``
"""
from __future__ import annotations

from datetime import UTC, datetime
import json
import os
import re
from typing import Any, Mapping, Sequence
import urllib.parse
import uuid

from agent.redact import redact_sensitive_text
from agent.redact_structured import redact_structured
from hermes_cli.control_plane import ControlPlaneError
from hermes_cli.run_exit_envelope import write_run_exit_envelope

VALID_ASK_KINDS: frozenset[str] = frozenset(
    {"decision", "approval", "physical_step", "user_terminal", "pr_approval", "free_text"}
)
NO_CHOICE_REQUIRED_ASK_KINDS: frozenset[str] = frozenset({"physical_step", "user_terminal", "free_text"})
HUMAN_ASK_BLOCK_KINDS: frozenset[str] = frozenset(
    {"human", "needs_input", "human_decision", "human_physical_step", "capability"}
)
VALID_CHOICE_ACTIONS: frozenset[str] = frozenset(
    {"release", "retry", "archive", "keep_parked", "select_value"}
)
VALID_WAIT_KINDS: frozenset[str] = frozenset(
    {
        "clock",
        "timer",
        "ci",
        "deploy",
        "card",
        "card_state",
        "card_comment",
        "github_pr_checks",
        "github_run",
        "merge_queue",
        "release_sha",
        "git_ancestor",
        "named_probe",
        "external",
        "chat",
    }
)
CP_WAITS_ENDPOINT_KINDS: frozenset[str] = frozenset(
    {
        "clock",
        "timer",
        "ci",
        "deploy",
        "card",
        "card_state",
        "card_comment",
        "github_pr_checks",
        "github_run",
        "merge_queue",
        "release_sha",
        "git_ancestor",
        "named_probe",
    }
)
CLOCK_WAIT_KINDS: frozenset[str] = frozenset({"clock", "timer"})
CARD_WAIT_KINDS: frozenset[str] = frozenset({"card", "card_state"})
CI_DELIVERY_WAIT_KINDS: frozenset[str] = frozenset({"ci", "github_pr_checks", "github_run", "merge_queue"})
DEPLOY_DELIVERY_WAIT_KINDS: frozenset[str] = frozenset({"deploy", "release_sha", "git_ancestor"})

VALID_AUTHOR_KINDS: frozenset[str] = frozenset({"human", "agent", "system"})

_CP_WAIT_KIND_FIELDS: dict[str, tuple[str, ...]] = {
    "clock": (),
    "timer": (),
    "ci": ("repo", "pr_number", "git_sha", "gh_run_id"),
    "deploy": ("repo", "pr_number", "git_sha", "gh_run_id"),
    "card": ("target_card_id", "until_statuses", "from_statuses"),
    "card_state": ("target_card_id", "until_statuses", "from_statuses"),
    "card_comment": ("target_card_id", "author_kinds", "body_prefixes", "exclude_body_prefixes"),
    "github_pr_checks": ("repo", "pr_number", "git_sha"),
    "github_run": ("gh_run_id", "repo", "git_sha"),
    "merge_queue": ("repo", "pr_number", "git_sha", "gh_run_id"),
    "release_sha": ("git_sha", "repo"),
    "git_ancestor": ("repo", "git_sha", "branch"),
    "named_probe": ("probe_name", "repo"),
}

_STALE_WAIT_REASON_RE = re.compile(
    r"(?:\bdeferred\b|\bquota\b|\btransient\s+auth\b|\bcooldown\b)",
    re.IGNORECASE,
)
_DOMAIN_CARD_NOT_FOUND_RE = re.compile(r"\bcard\b.+\bnot\s+found\b", re.IGNORECASE)


def _ak():
    from hermes_cli import aurora_kanban

    return aurora_kanban


def _redact(value: Any) -> str:
    return redact_sensitive_text(str(value), force=True)


def _redact_opt(value: Any) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    return _redact(text) if text else None


def _redact_dict(data: Mapping[str, Any]) -> dict[str, Any]:
    redacted = redact_structured(dict(data))
    return dict(redacted) if isinstance(redacted, Mapping) else {}


def _is_domain_not_found_404(exc: Exception) -> bool:
    detail = getattr(exc, "detail", None)
    parts = [str(exc)]
    if isinstance(detail, Mapping):
        parts.extend(str(detail.get(k) or "") for k in ("detail", "message", "error"))
    elif detail is not None:
        parts.append(str(detail))
    return any(_DOMAIN_CARD_NOT_FOUND_RE.search(p) for p in parts if p)


def _bad_request(code: str, message: str) -> Exception:
    ak = _ak()
    return ak.AuroraKanbanError(400, message, detail={"code": code, "message": message})


def _cp_request(
    cli: Any,
    method: str,
    path: str,
    *,
    query: Mapping[str, Any] | None = None,
    body: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Perform an Aurora REST call across ``ControlPlaneClient``, ``AuroraKanbanClient``, and test doubles."""
    if hasattr(cli, "_request"):
        out = cli._request(method, path, query=query, body=body)
    else:
        out = cli.request(method, path, query=query, body=body)
    return out if isinstance(out, dict) else {"card": out}


def _cp_patch_card(cli: Any, tid: str, fields: Mapping[str, Any], *, actor: str) -> dict[str, Any]:
    ak = _ak()
    if hasattr(cli, "patch_card"):
        res = cli.patch_card(tid, fields, actor=actor)
        ak.invalidate_kanban_cache(tid)
        return res if isinstance(res, dict) else {"card": res}
    return ak.patch_card(tid, dict(fields), actor=actor, client=cli)


def _cp_add_dependency(cli: Any, waiting_card_id: str, prerequisite_card_id: str) -> dict[str, Any]:
    ak = _ak()
    if hasattr(cli, "add_dependency"):
        res = cli.add_dependency(waiting_card_id, prerequisite_card_id)
    else:
        res = _cp_request(
            cli,
            "POST",
            f"/v1/cards/{urllib.parse.quote(waiting_card_id, safe='')}/dependencies",
            body={"child_id": prerequisite_card_id},
        )
    ak.invalidate_kanban_cache(waiting_card_id)
    ak.invalidate_kanban_cache(prerequisite_card_id)
    return res if isinstance(res, dict) else {"card": res}


def is_structural_v1_human_request(
    hr: Mapping[str, Any] | None,
    choices: Sequence[Any] | None = None,
) -> bool:
    """Return True iff ``hr`` carries structured v1 human-ask fields and valid choice count."""
    if not isinstance(hr, Mapping):
        return False
    for req_key in ("situation", "tried", "why_human"):
        if not str(hr.get(req_key) or "").strip():
            return False
    ask_kind = str(hr.get("ask_kind") or "").strip().lower()
    if ask_kind in NO_CHOICE_REQUIRED_ASK_KINDS:
        return True
    eff_choices = choices if choices is not None else hr.get("choices")
    return isinstance(eff_choices, Sequence) and not isinstance(eff_choices, (str, bytes)) and len(eff_choices) >= 2


def parse_uuid_pair(run_id: str, lease_token: str) -> tuple[str, str] | None:
    """Return canonical ``(run_id, lease_token)`` UUID strings when both parse as valid UUIDs."""
    if not run_id or not lease_token:
        return None
    try:
        return str(uuid.UUID(run_id)), str(uuid.UUID(lease_token))
    except (ValueError, AttributeError, TypeError):
        return None


def clean_wake_check(raw: Any) -> str:
    """Normalize an opaque ``wake_check`` shell command without regex-parsing its contents."""
    if raw is None:
        return ""
    s = str(raw).strip()
    if not s or s.lower() in ("/bin/false", "false", "/usr/bin/false"):
        return ""
    return s


_EPHEMERAL_WAKE_CHECK_MARKERS: tuple[str, ...] = (
    "/tmp/hermes-work/",  # no-tmp: ok — denylist detecting ephemeral EC2 worker scratch path
    "/Library/Caches/hermes-worker/work/",
    "/.hermes/kanban/workspaces/",
)
_GENERIC_WORK_ROOTS: frozenset[str] = frozenset(
    # no-tmp: ok — guard preventing generic /tmp root from matching all commands via HERMES_WORKER_WORK_ROOT
    {"", "/", "/tmp", "/private", "/private/tmp", "/var", "/var/tmp", "/Users", "/home"}
)
_REPO_SLUG_RE = re.compile(r"^[\w.-]+/[\w.-]+$")


def _contains_path_prefix(cmd: str, prefix_with_slash: str) -> bool:
    trimmed = prefix_with_slash.rstrip("/")
    if not trimmed:
        return False
    return (
        prefix_with_slash in cmd
        or cmd.endswith(trimmed)
        or any(f"{trimmed}{sep}" in cmd for sep in (" ", "\t", "\n", "'", '"', ";", "&", "|", ")"))
    )


def reject_ephemeral_wake_check(
    cmd: str,
    *,
    env: Mapping[str, str] | None = None,
) -> None:
    """Reject ``wake_check`` commands that reference per-run ephemeral worker scratch directories.

    Strictly checks ephemeral worker workspace roots; never regex-parses ``cmd`` to infer
    ``wait.kind`` or ``wait.target``.
    """
    cleaned = clean_wake_check(cmd)
    if not cleaned:
        return

    matched: str | None = None
    for marker in _EPHEMERAL_WAKE_CHECK_MARKERS:
        if _contains_path_prefix(cleaned, marker):
            matched = marker
            break

    if matched is None:
        if "$HERMES_WORKER_WORK_ROOT" in cleaned or "${HERMES_WORKER_WORK_ROOT}" in cleaned:
            matched = "$HERMES_WORKER_WORK_ROOT"
        else:
            src_env = os.environ if env is None else env
            raw_root = str(src_env.get("HERMES_WORKER_WORK_ROOT") or "").strip()
            norm_root = raw_root.rstrip("/")
            if norm_root.startswith("/") and norm_root not in _GENERIC_WORK_ROOTS:
                dynamic_marker = f"{norm_root}/"
                if _contains_path_prefix(cleaned, dynamic_marker):
                    matched = dynamic_marker

    if matched is not None:
        raise _bad_request(
            "ephemeral_wake_check_path",
            f"ephemeral_wake_check_path: wake_check references per-run worker scratch directory ({matched!r}). "
            # no-tmp: ok — error text explaining why ephemeral /tmp/hermes-work worker paths are invalid
            "Per-run worker scratch paths (/tmp/hermes-work/..., .../Library/Caches/hermes-worker/work/..., "
            "and ~/.hermes/kanban/workspaces/...) are deleted when the run exits and do not exist on hermes-hub "
            "where wake_runner executes. Omit wake_check when using a typed structural wait "
            "(merge_queue, github_pr_checks, github_run, git_ancestor, card_state, card_comment), "
            "or use a self-contained command / persistent hub path.",
        )


def parse_iso_deadline(raw: Any, *, field_name: str = "deadline_at") -> str:
    """Validate an ISO-8601 timestamp (supporting ``Z`` and ``[+-]HH:MM`` offsets) and return normalized ISO text."""
    if raw is None or isinstance(raw, bool):
        raise _bad_request("invalid_wake_deadline", f"{field_name} must be a valid ISO-8601 timestamp string")
    text = str(raw).strip()
    if not text:
        raise _bad_request("invalid_wake_deadline", f"{field_name} is required and cannot be empty")
    try:
        dt = datetime.fromisoformat(text)
    except ValueError as exc:
        raise _bad_request("invalid_wake_deadline", f"Invalid ISO-8601 {field_name}: {text!r}") from exc
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return text if ("Z" in text or "+" in text[10:] or "-" in text[10:]) else dt.isoformat()


def _parse_wait_input(raw_wait: Any) -> dict[str, Any] | None:
    if raw_wait is None:
        return None
    if isinstance(raw_wait, Mapping):
        return dict(raw_wait)
    if isinstance(raw_wait, str):
        s = raw_wait.strip()
        if not s:
            return None
        if s.startswith("{"):
            try:
                parsed = json.loads(s)
            except ValueError as exc:
                raise _bad_request("invalid_wait_payload", f"Invalid JSON wait payload: {exc}") from exc
            if not isinstance(parsed, dict):
                raise _bad_request("invalid_wait_payload", "wait JSON must decode to an object")
            return parsed
        if ":" in s:
            k_part, t_part = s.split(":", 1)
            return {"kind": k_part.strip().lower(), "target": t_part.strip()}
        return {"kind": s.lower()}
    raise _bad_request("invalid_wait_payload", "wait must be an object or KIND:TARGET string")


def _pos_int(val: Any) -> int | None:
    if isinstance(val, int) and not isinstance(val, bool) and val >= 1:
        return val
    return None


def _clean_status_list(raw_sts: Any) -> list[str] | None:
    if isinstance(raw_sts, Sequence) and not isinstance(raw_sts, (str, bytes)):
        cleaned = [str(s).strip().lower() for s in raw_sts if str(s).strip()]
        return cleaned or None
    return None


def _validate_clock_wait(data: Mapping[str, Any], _eff_wc: str) -> dict[str, Any]:
    out: dict[str, Any] = {"kind": str(data["kind"])}
    raw_target = str(data.get("target") or data.get("ref") or "").strip()
    if raw_target:
        out["target"] = raw_target
    return out


def _validate_card_wait(data: Mapping[str, Any], _eff_wc: str) -> dict[str, Any]:
    kind = str(data["kind"])
    tcid = str(data.get("target_card_id") or data.get("target") or data.get("ref") or "").strip()
    if not tcid:
        raise _bad_request("missing_wait_target", f"{kind} wait requires explicit target or target_card_id")
    out: dict[str, Any] = {"kind": kind, "target": tcid, "target_card_id": tcid}
    for st_key in ("until_statuses", "from_statuses"):
        cleaned = _clean_status_list(data.get(st_key))
        if cleaned:
            out[st_key] = cleaned
    return out


def _clean_comment_prefixes(raw_prefixes: Any, *, field_name: str) -> list[str]:
    if not isinstance(raw_prefixes, (list, tuple)):
        raise _bad_request(
            "invalid_wait_payload",
            f"card_comment {field_name} must be a non-empty list of non-blank strings",
        )
    if any(not isinstance(item, str) for item in raw_prefixes):
        raise _bad_request(
            "invalid_wait_payload",
            f"card_comment {field_name} must be a non-empty list of non-blank strings",
        )
    cleaned = [item.lstrip() for item in raw_prefixes if item.strip()]
    if not cleaned:
        raise _bad_request(
            "invalid_wait_payload",
            f"card_comment {field_name} must be a non-empty list of non-blank strings",
        )
    return cleaned


def _validate_card_comment_wait(data: Mapping[str, Any], eff_wc: str) -> dict[str, Any]:
    tcid = str(data.get("target_card_id") or data.get("target") or data.get("ref") or "").strip()
    if eff_wc and not tcid:
        raise _bad_request("missing_wait_target", "card_comment wait with wake_check requires target_card_id")
    out: dict[str, Any] = {"kind": "card_comment"}
    if tcid:
        out["target"] = tcid
        out["target_card_id"] = tcid
    authors = _clean_status_list(data.get("author_kinds"))
    if authors:
        invalid_authors = [a for a in authors if a not in VALID_AUTHOR_KINDS]
        if invalid_authors:
            raise _bad_request(
                "invalid_author_kinds",
                f"card_comment author_kinds must be a subset of {sorted(VALID_AUTHOR_KINDS)} (got {invalid_authors!r})",
            )
        out["author_kinds"] = authors
    raw_pred = data.get("predicate") if isinstance(data.get("predicate"), Mapping) else {}
    for pkey in ("body_prefixes", "exclude_body_prefixes"):
        has_top = pkey in data and data.get(pkey) is not None
        has_pred = pkey in raw_pred and raw_pred.get(pkey) is not None
        if has_top or has_pred:
            raw_val = data.get(pkey) if has_top else raw_pred.get(pkey)
            out[pkey] = _clean_comment_prefixes(raw_val, field_name=pkey)
    return out


_GITHUB_URL_PREFIXES = (
    "https://github.com/",
    "http://github.com/",
    "https://www.github.com/",
    "http://www.github.com/",
)


def _split_url_sha_suffix(text: str) -> tuple[str, str]:
    idx = text.lower().find("github.com/")
    if idx < 0:
        return text, ""
    after_host = text[idx + len("github.com/") :]
    if "@" not in after_host:
        return text, ""
    cand_url, cand_sha = text.rsplit("@", 1)
    cand_sha = cand_sha.split("?", 1)[0].split("#", 1)[0].strip()
    if cand_sha and "/" not in cand_sha and not any(ch.isspace() for ch in cand_sha):
        return cand_url, cand_sha
    return text, ""


def _parse_github_url_wait_target(text: str) -> dict[str, Any]:
    url_part, sha_suffix = _split_url_sha_suffix(text)
    parsed = urllib.parse.urlparse(url_part)
    segs = [s for s in parsed.path.strip("/").split("/") if s]
    out: dict[str, Any] = {}
    if len(segs) >= 2:
        repo_leaf = segs[1][:-4] if segs[1].lower().endswith(".git") else segs[1]
        repo_cand = f"{segs[0]}/{repo_leaf}"
        if _REPO_SLUG_RE.match(repo_cand):
            out["repo"] = repo_cand
        seg2 = segs[2].lower() if len(segs) >= 3 else ""
        if len(segs) >= 4 and seg2 in ("pull", "pulls") and segs[3].isdigit() and int(segs[3]) >= 1:
            out["pr_number"] = int(segs[3])
            if len(segs) >= 6 and segs[4].lower() in ("commits", "commit") and segs[5]:
                out["git_sha"] = segs[5]
        elif len(segs) >= 5 and seg2 == "actions" and segs[3].lower() == "runs" and segs[4].isdigit() and int(segs[4]) >= 1:
            out["gh_run_id"] = int(segs[4])
        elif len(segs) >= 4 and seg2 in ("commit", "commits") and segs[3]:
            out["git_sha"] = segs[3]
    if sha_suffix:
        out["git_sha"] = sha_suffix
    return out


def _parse_github_shorthand_wait_target(text: str) -> dict[str, Any]:
    out: dict[str, Any] = {}
    left = text
    if "@" in left:
        left_part, sha_part = left.rsplit("@", 1)
        left = left_part.strip()
        sha_part = sha_part.strip()
        if sha_part:
            out["git_sha"] = sha_part

    if "#" in left:
        r_part, p_part = left.rsplit("#", 1)
        r_part, p_part = r_part.strip(), p_part.strip()
        if r_part and _REPO_SLUG_RE.match(r_part):
            out["repo"] = r_part
        if p_part.isdigit() and int(p_part) >= 1:
            out["pr_number"] = int(p_part)
    elif ":" in left:
        r_part, run_part = left.rsplit(":", 1)
        r_part, run_part = r_part.strip(), run_part.strip()
        if r_part and _REPO_SLUG_RE.match(r_part):
            out["repo"] = r_part
        if run_part.isdigit() and int(run_part) >= 1:
            out["gh_run_id"] = int(run_part)
    elif left.isdigit() and int(left) >= 1:
        out["bare_run_id"] = int(left)
    elif _REPO_SLUG_RE.match(left):
        out["repo"] = left
    return out


def _parse_github_wait_target(raw_target: str) -> dict[str, Any]:
    """Extract structured ``repo`` / ``pr_number`` / ``gh_run_id`` / ``git_sha`` from an explicit ``wait.target``.

    Supports GitHub PR/run/commit URLs and ``owner/repo#pr@sha``, ``owner/repo:run_id@sha``, ``owner/repo@sha``
    shorthands. Never inspects ``wake_check`` or ``schedule_reason``.
    """
    text = raw_target.strip()
    if not text:
        return {}
    if text.lower().startswith(_GITHUB_URL_PREFIXES):
        return _parse_github_url_wait_target(text)
    if "://" in text or any(ch.isspace() for ch in text):
        return {}
    return _parse_github_shorthand_wait_target(text)


def _validate_ci_wait(data: Mapping[str, Any], _eff_wc: str) -> dict[str, Any]:
    raw_target = str(data.get("target") or data.get("ref") or "").strip()
    parsed = _parse_github_wait_target(raw_target)
    raw_repo = str(data.get("repo") or "").strip()
    repo = raw_repo or str(parsed.get("repo") or "")
    tgt = raw_target or repo
    if not tgt:
        raise _bad_request("missing_wait_target", "ci wait requires explicit non-empty wait.target (or repo)")
    out: dict[str, Any] = {"kind": "ci", "target": tgt}
    if repo:
        out["repo"] = repo
    elif "/" in tgt and "://" not in tgt and not any(ch.isspace() for ch in tgt):
        out["repo"] = tgt.split("#", 1)[0].split("@", 1)[0].split(":", 1)[0].strip()
    pr_num = _pos_int(data.get("pr_number")) or parsed.get("pr_number")
    if pr_num is not None:
        out["pr_number"] = pr_num
    raw_sha = str(data.get("git_sha") or "").strip() or str(parsed.get("git_sha") or "")
    if raw_sha:
        out["git_sha"] = raw_sha
    run_id = _pos_int(data.get("gh_run_id")) or parsed.get("gh_run_id")
    if run_id is not None:
        out["gh_run_id"] = run_id
    return out


def _validate_deploy_wait(data: Mapping[str, Any], _eff_wc: str) -> dict[str, Any]:
    raw_target = str(data.get("target") or data.get("ref") or "").strip()
    parsed = _parse_github_wait_target(raw_target)
    raw_repo = str(data.get("repo") or "").strip() or str(parsed.get("repo") or "")
    raw_sha = str(data.get("git_sha") or "").strip() or str(parsed.get("git_sha") or "")
    tgt = raw_target or raw_repo or raw_sha
    if not tgt:
        raise _bad_request(
            "missing_wait_target",
            "deploy wait requires explicit non-empty wait.target (or repo / git_sha)",
        )
    out: dict[str, Any] = {"kind": "deploy", "target": tgt}
    if raw_repo:
        out["repo"] = raw_repo
    pr_num = _pos_int(data.get("pr_number"))
    if pr_num is not None:
        out["pr_number"] = pr_num
    if raw_sha:
        out["git_sha"] = raw_sha
    run_id = _pos_int(data.get("gh_run_id"))
    if run_id is not None:
        out["gh_run_id"] = run_id
    return out


def _split_repo_hash_pr(raw_target: str, repo: str, pr_num: int | None) -> tuple[str, int | None]:
    parsed = _parse_github_wait_target(raw_target)
    repo = repo or str(parsed.get("repo") or "")
    if pr_num is None and parsed.get("pr_number") is not None:
        pr_num = int(parsed["pr_number"])
    if (not repo or pr_num is None) and raw_target and "#" in raw_target and "://" not in raw_target:
        r_part, p_part = raw_target.split("@", 1)[0].rsplit("#", 1)
        repo = repo or r_part.strip()
        if pr_num is None and p_part.strip().isdigit():
            pr_num = int(p_part.strip())
    return repo, pr_num


def _validate_github_pr_checks_wait(data: Mapping[str, Any], _eff_wc: str) -> dict[str, Any]:
    raw_target = str(data.get("target") or data.get("ref") or "").strip()
    parsed = _parse_github_wait_target(raw_target)
    repo, pr_num = _split_repo_hash_pr(
        raw_target,
        str(data.get("repo") or "").strip(),
        _pos_int(data.get("pr_number")),
    )
    if not repo or pr_num is None:
        raise _bad_request(
            "missing_wait_target",
            "github_pr_checks wait requires repo and pr_number >= 1 (or target='owner/repo#pr')",
        )
    out: dict[str, Any] = {
        "kind": "github_pr_checks",
        "repo": repo,
        "pr_number": pr_num,
        "target": raw_target or f"{repo}#{pr_num}",
    }
    raw_sha = str(data.get("git_sha") or "").strip() or str(parsed.get("git_sha") or "")
    if raw_sha:
        out["git_sha"] = raw_sha
    return out


def _validate_github_run_wait(data: Mapping[str, Any], _eff_wc: str) -> dict[str, Any]:
    raw_target = str(data.get("target") or data.get("ref") or "").strip()
    parsed = _parse_github_wait_target(raw_target)
    raw_repo = str(data.get("repo") or "").strip() or str(parsed.get("repo") or "")
    run_num = _pos_int(data.get("gh_run_id")) or parsed.get("gh_run_id") or parsed.get("bare_run_id")
    if run_num is None:
        raise _bad_request("missing_wait_target", "github_run wait requires gh_run_id >= 1")
    out: dict[str, Any] = {
        "kind": "github_run",
        "gh_run_id": run_num,
        "target": raw_target or (f"{raw_repo}:{run_num}" if raw_repo else str(run_num)),
    }
    if raw_repo:
        out["repo"] = raw_repo
    raw_sha = str(data.get("git_sha") or "").strip() or str(parsed.get("git_sha") or "")
    if raw_sha:
        out["git_sha"] = raw_sha
    return out


def _validate_merge_queue_wait(data: Mapping[str, Any], _eff_wc: str) -> dict[str, Any]:
    raw_target = str(data.get("target") or data.get("ref") or "").strip()
    parsed = _parse_github_wait_target(raw_target)
    raw_repo = str(data.get("repo") or "").strip()
    repo = raw_repo or str(parsed.get("repo") or "")
    if not repo and raw_target and "://" not in raw_target:
        repo = raw_target.split("#", 1)[0].split("@", 1)[0].strip()
    if not repo:
        raise _bad_request("missing_wait_target", "merge_queue wait requires repo or target")
    _, pr_num = _split_repo_hash_pr(raw_target, repo, _pos_int(data.get("pr_number")))
    out: dict[str, Any] = {
        "kind": "merge_queue",
        "repo": repo,
        "target": raw_target or (f"{repo}#{pr_num}" if pr_num else repo),
    }
    if pr_num is not None:
        out["pr_number"] = pr_num
    raw_sha = str(data.get("git_sha") or "").strip() or str(parsed.get("git_sha") or "")
    if raw_sha:
        out["git_sha"] = raw_sha
    run_id = _pos_int(data.get("gh_run_id")) or parsed.get("gh_run_id")
    if run_id is not None:
        out["gh_run_id"] = run_id
    return out


def _split_repo_at_sha(raw_target: str, repo: str, sha: str) -> tuple[str, str]:
    parsed = _parse_github_wait_target(raw_target)
    repo = repo or str(parsed.get("repo") or "")
    sha = sha or str(parsed.get("git_sha") or "")
    if (not repo or not sha) and raw_target and "@" in raw_target and "://" not in raw_target:
        r_part, s_part = raw_target.rsplit("@", 1)
        r_clean = r_part.split("#", 1)[0].split(":", 1)[0].strip()
        repo = repo or r_clean
        sha = sha or s_part.strip()
    return repo, sha


def _validate_release_sha_wait(data: Mapping[str, Any], _eff_wc: str) -> dict[str, Any]:
    raw_target = str(data.get("target") or data.get("ref") or "").strip()
    repo, sha = _split_repo_at_sha(
        raw_target,
        str(data.get("repo") or "").strip(),
        str(data.get("git_sha") or "").strip(),
    )
    sha = sha or raw_target
    if not sha:
        raise _bad_request("missing_wait_target", "release_sha wait requires git_sha or target")
    out: dict[str, Any] = {
        "kind": "release_sha",
        "git_sha": sha,
        "target": raw_target or (f"{repo}@{sha}" if repo else sha),
    }
    if repo:
        out["repo"] = repo
    return out


def _validate_git_ancestor_wait(data: Mapping[str, Any], _eff_wc: str) -> dict[str, Any]:
    raw_target = str(data.get("target") or data.get("ref") or "").strip()
    repo, sha = _split_repo_at_sha(
        raw_target,
        str(data.get("repo") or "").strip(),
        str(data.get("git_sha") or "").strip(),
    )
    if not repo or not sha:
        raise _bad_request("missing_wait_target", "git_ancestor wait requires repo and git_sha")
    out: dict[str, Any] = {
        "kind": "git_ancestor",
        "repo": repo,
        "git_sha": sha,
        "target": raw_target or f"{repo}@{sha}",
    }
    if data.get("branch"):
        out["branch"] = str(data["branch"]).strip()
    return out


def _validate_named_probe_wait(data: Mapping[str, Any], _eff_wc: str) -> dict[str, Any]:
    raw_target = str(data.get("target") or data.get("ref") or "").strip()
    probe = str(data.get("probe_name") or "").strip() or raw_target
    if not probe:
        raise _bad_request("missing_wait_target", "named_probe wait requires probe_name or target")
    out: dict[str, Any] = {"kind": "named_probe", "probe_name": probe, "target": raw_target or probe}
    raw_repo = str(data.get("repo") or "").strip()
    if raw_repo:
        out["repo"] = raw_repo
    return out


def _validate_external_wait(data: Mapping[str, Any], _eff_wc: str) -> dict[str, Any]:
    raw_target = str(data.get("target") or data.get("ref") or "").strip()
    if not raw_target:
        raise _bad_request("missing_wait_target", "external wait requires non-empty target/ref")
    return {"kind": "external", "target": raw_target}


def _validate_chat_wait(data: Mapping[str, Any], _eff_wc: str) -> dict[str, Any]:
    raw_target = str(data.get("target") or data.get("ref") or "").strip()
    note_s = str(data.get("note") or data.get("why") or "").strip()
    if not raw_target and not note_s:
        raise _bad_request("missing_wait_target", "chat wait requires target or note/why")
    out: dict[str, Any] = {"kind": "chat"}
    if raw_target:
        out["target"] = raw_target
    return out


_KIND_VALIDATORS = {
    "clock": _validate_clock_wait,
    "timer": _validate_clock_wait,
    "card": _validate_card_wait,
    "card_state": _validate_card_wait,
    "card_comment": _validate_card_comment_wait,
    "ci": _validate_ci_wait,
    "deploy": _validate_deploy_wait,
    "github_pr_checks": _validate_github_pr_checks_wait,
    "github_run": _validate_github_run_wait,
    "merge_queue": _validate_merge_queue_wait,
    "release_sha": _validate_release_sha_wait,
    "git_ancestor": _validate_git_ancestor_wait,
    "named_probe": _validate_named_probe_wait,
    "external": _validate_external_wait,
    "chat": _validate_chat_wait,
}


def _awaiting_to_wait_dict(
    raw_awaiting: Any,
    normalized_awaiting: Mapping[str, Any] | None,
) -> dict[str, Any] | None:
    if isinstance(raw_awaiting, Mapping):
        akind_raw = str(raw_awaiting.get("kind") or "").strip().lower()
        aref_raw = str(raw_awaiting.get("ref") or raw_awaiting.get("target") or "").strip()
        if akind_raw in ("ci", "deploy", "card", "external") and not aref_raw:
            raise _bad_request("missing_wait_target", f"{akind_raw} wait requires non-empty target/ref")
    if normalized_awaiting is None:
        return None
    wait_in: dict[str, Any] = {"kind": str(normalized_awaiting.get("kind") or "").strip().lower()}
    if normalized_awaiting.get("ref"):
        wait_in["target"] = str(normalized_awaiting["ref"]).strip()
    if normalized_awaiting.get("why"):
        wait_in["note"] = str(normalized_awaiting["why"]).strip()
    for extra_k in ("gateway", "board"):
        if normalized_awaiting.get(extra_k):
            wait_in[extra_k] = normalized_awaiting[extra_k]
    return wait_in


def normalize_and_validate_wait(
    *,
    raw_wait: Any = None,
    raw_awaiting: Any = None,
    normalized_awaiting: Mapping[str, Any] | None = None,
    wake_check: Any = None,
    until: str = "",
    clock_only: bool = False,
    env: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """Strictly validate and normalize a structured ``wait`` object at write time (HTTP 400 on violation)."""
    if until:
        parse_iso_deadline(until, field_name="scheduled_until")

    wait_in = _parse_wait_input(raw_wait) or _awaiting_to_wait_dict(raw_awaiting, normalized_awaiting)
    raw_pred_in: dict[str, Any] | None = None
    if isinstance(wait_in, Mapping) and "predicate" in wait_in and wait_in["predicate"] is not None:
        if not isinstance(wait_in["predicate"], Mapping):
            raise _bad_request("invalid_wait_payload", "wait.predicate must be an object")
        raw_pred_in = dict(wait_in["predicate"])
        if raw_pred_in.get("wake_check") is not None and str(raw_pred_in.get("wake_check")).strip():
            reject_ephemeral_wake_check(str(raw_pred_in["wake_check"]), env=env)
        raw_pred_in.pop("wake_check", None)

    eff_wc = clean_wake_check(
        wake_check if wake_check is not None and str(wake_check).strip() else (wait_in or {}).get("wake_check")
    )
    if eff_wc:
        reject_ephemeral_wake_check(eff_wc, env=env)
    if clock_only and eff_wc:
        raise _bad_request(
            "wake_check_requires_explicit_wait_target",
            "clock_only cannot be combined with wake_check; supply explicit non-clock wait.kind and wait.target",
        )

    raw_kind = str((wait_in or {}).get("kind") or "").strip().lower()
    if not raw_kind:
        if eff_wc:
            raise _bad_request(
                "wake_check_requires_explicit_wait",
                "wake_check requires explicit wait.kind and wait.target (wake_check is never regex-parsed)",
            )
        clock_out: dict[str, Any] = {"kind": "clock"}
        if raw_pred_in:
            clock_out["predicate"] = raw_pred_in
        return clock_out

    validator = _KIND_VALIDATORS.get(raw_kind)
    if validator is None:
        raise _bad_request("invalid_wait_kind", f"Unsupported wait.kind {raw_kind!r}")
    if eff_wc and raw_kind in CLOCK_WAIT_KINDS:
        raise _bad_request(
            "wake_check_requires_explicit_wait_target",
            "wake_check cannot use a clock/timer wait; supply explicit non-clock wait.kind and wait.target",
        )

    data = {**(wait_in or {}), "kind": raw_kind}
    out = validator(data, eff_wc)
    if raw_pred_in:
        cleaned_pred = dict(raw_pred_in)
        for pkey in ("body_prefixes", "exclude_body_prefixes"):
            if pkey in out:
                cleaned_pred[pkey] = list(out[pkey])
        out["predicate"] = cleaned_pred
    if isinstance(data.get("args"), Mapping) and data["args"]:
        out["args"] = dict(data["args"])
    if data.get("note"):
        out["note"] = str(data["note"]).strip()[:600]
    for k_extra in ("gateway", "board"):
        if data.get(k_extra):
            out[k_extra] = str(data[k_extra]).strip()
    return out


def _resolve_cp_wait_kind_and_source(
    normalized_wait: Mapping[str, Any],
    *,
    eff_wc: str,
    clock_only: bool,
) -> tuple[str, dict[str, Any]]:
    raw_kind = str(normalized_wait.get("kind") or "").strip().lower()
    if raw_kind in CP_WAITS_ENDPOINT_KINDS:
        return raw_kind, dict(normalized_wait)
    if eff_wc:
        probe = str(normalized_wait.get("target") or normalized_wait.get("note") or raw_kind).strip()
        return "named_probe", {
            **dict(normalized_wait),
            "kind": "named_probe",
            "probe_name": probe,
            "target": str(normalized_wait.get("target") or probe).strip(),
        }
    if clock_only:
        return "clock", {**dict(normalized_wait), "kind": "clock"}
    supported = sorted(CP_WAITS_ENDPOINT_KINDS - CLOCK_WAIT_KINDS)
    raise _bad_request(
        "invalid_wait_kind",
        f"wait kind {raw_kind!r} has no native Aurora poller and requires wake_check "
        f"(or clock_only=True for a pure time wait); prefer a typed wait kind {supported}",
    )


def _extract_wait_kind_fields_and_predicate(
    source: Mapping[str, Any],
    *,
    kind: str,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Extract kind-specific top-level CP fields and redacted ``predicate`` for a wait."""
    kind_fields: dict[str, Any] = {}
    for key in _CP_WAIT_KIND_FIELDS.get(kind, ()):
        if key in source and source[key] is not None and source[key] != "":
            kind_fields[key] = source[key]

    predicate: dict[str, Any] = {}
    if isinstance(source.get("predicate"), Mapping):
        predicate.update(_redact_dict(source["predicate"]))
        predicate.pop("wake_check", None)
    if kind == "card_comment":
        for pkey in ("body_prefixes", "exclude_body_prefixes"):
            val = kind_fields.get(pkey) if pkey in kind_fields else source.get(pkey)
            if isinstance(val, list):
                predicate[pkey] = list(val)
    if isinstance(source.get("args"), Mapping) and source["args"]:
        predicate["args"] = _redact_dict(source["args"])
    for routing_k in ("gateway", "board"):
        if source.get(routing_k):
            predicate[routing_k] = str(source[routing_k]).strip()
    return kind_fields, predicate


def project_cp_schedule_wait(
    normalized_wait: Mapping[str, Any],
    *,
    eff_wc: str = "",
    clock_only: bool = False,
    tid: str = "",
) -> dict[str, Any]:
    """Project a client-normalized ``wait`` dict into an exact Aurora CP ``CreateWaitPayload``-valid dict."""
    raw_kind = str(normalized_wait.get("kind") or "").strip().lower()
    if tid and raw_kind in CARD_WAIT_KINDS and str(normalized_wait.get("target_card_id") or "").strip() == tid:
        raise _bad_request("self_card_wait", f"{raw_kind} wait target_card_id cannot equal card_id ({tid})")

    eff_kind, source = _resolve_cp_wait_kind_and_source(normalized_wait, eff_wc=eff_wc, clock_only=clock_only)
    out: dict[str, Any] = {"kind": eff_kind}
    if source.get("target"):
        out["target"] = str(source["target"]).strip()
    if source.get("note"):
        out["note"] = _redact(source["note"])[:600]
    kind_fields, predicate = _extract_wait_kind_fields_and_predicate(source, kind=eff_kind)
    out.update(kind_fields)
    if predicate:
        out["predicate"] = predicate
    return out


def _iter_active_card_waits(card: Mapping[str, Any]) -> list[Mapping[str, Any]]:
    waits_list = card.get("waits")
    if not isinstance(waits_list, Sequence) or isinstance(waits_list, (str, bytes)):
        return []
    out: list[Mapping[str, Any]] = []
    for item in waits_list:
        if not isinstance(item, Mapping):
            continue
        st = str(item.get("state") or "waiting").strip().lower()
        if st in ("", "waiting"):
            out.append(item)
    return out


def extract_card_wake_check(card: Mapping[str, Any], meta: Mapping[str, Any] | None = None) -> str:
    """Read opaque ``wake_check`` from active ``card.waits`` first, falling back to ``metadata.wake_check``."""
    for item in _iter_active_card_waits(card):
        pred = item.get("predicate") if isinstance(item.get("predicate"), Mapping) else {}
        wc = clean_wake_check(pred.get("wake_check") or item.get("wake_check"))
        if wc:
            return wc
    eff_meta = meta if isinstance(meta, Mapping) else (
        card.get("metadata") if isinstance(card.get("metadata"), Mapping) else {}
    )
    return clean_wake_check(eff_meta.get("wake_check"))


def extract_card_watch(card: Mapping[str, Any], meta: Mapping[str, Any] | None = None) -> bool:
    """Read ``watch`` flag from active ``card.waits`` ``predicate`` first, falling back to ``metadata.watch``."""
    for item in _iter_active_card_waits(card):
        pred = item.get("predicate") if isinstance(item.get("predicate"), Mapping) else {}
        if isinstance(pred.get("watch"), bool):
            return pred["watch"]
    eff_meta = meta if isinstance(meta, Mapping) else (
        card.get("metadata") if isinstance(card.get("metadata"), Mapping) else {}
    )
    return eff_meta.get("watch") is True


def extract_card_clock_only(card: Mapping[str, Any], meta: Mapping[str, Any] | None = None) -> bool:
    """Read ``clock_only`` flag from active ``card.waits`` ``predicate`` first, falling back to ``metadata``."""
    active_waits = _iter_active_card_waits(card)
    for item in active_waits:
        pred = item.get("predicate") if isinstance(item.get("predicate"), Mapping) else {}
        if isinstance(pred.get("clock_only"), bool):
            return pred["clock_only"]
    if active_waits:
        if any(str(w.get("kind") or "").strip().lower() not in CLOCK_WAIT_KINDS for w in active_waits):
            return False
    eff_meta = meta if isinstance(meta, Mapping) else (
        card.get("metadata") if isinstance(card.get("metadata"), Mapping) else {}
    )
    return bool(eff_meta.get("clock_only"))


def extract_structured_card_wait(card: Mapping[str, Any], meta: Mapping[str, Any]) -> dict[str, Any] | None:
    """Read structured wait state from ``card.waits`` or ``metadata.wait`` (never regex-parsing ``wake_check``)."""
    for item in _iter_active_card_waits(card):
        kind = str(item.get("kind") or "").strip().lower()
        if not kind:
            continue
        pred = item.get("predicate") if isinstance(item.get("predicate"), Mapping) else {}
        target = str(
            item.get("target")
            or pred.get("target")
            or item.get("target_card_id")
            or (f"{item['repo']}#{item['pr_number']}" if item.get("repo") and item.get("pr_number") else "")
            or (f"{item['repo']}@{item['git_sha']}" if item.get("repo") and item.get("git_sha") else "")
            or item.get("repo")
            or item.get("git_sha")
            or item.get("probe_name")
            or (str(item["gh_run_id"]) if item.get("gh_run_id") else "")
        ).strip()
        out = dict(item)
        out["kind"] = kind
        if target:
            out["target"] = target
        if isinstance(pred.get("watch"), bool):
            out.setdefault("watch", pred["watch"])
        if isinstance(pred.get("clock_only"), bool):
            out.setdefault("clock_only", pred["clock_only"])
        return out

    if extract_card_clock_only(card, meta) or bool(meta.get("quota_failover")):
        return None
    schedule_reason = str(meta.get("schedule_reason") or "").strip()
    if _STALE_WAIT_REASON_RE.search(schedule_reason):
        return None
    raw_meta_wait: Any = meta.get("wait")
    if schedule_reason.startswith("kanban_continue:"):
        cont = meta.get("continuation")
        raw_meta_wait = cont.get("wait") if isinstance(cont, Mapping) else None
    if isinstance(raw_meta_wait, Mapping):
        kind = str(raw_meta_wait.get("kind") or "").strip().lower()
        if kind:
            return dict(raw_meta_wait, kind=kind)
    return None


def normalize_ask_choices(
    raw_choices: Any,
    *,
    recommended_choice_id: str | None = None,
    redact_text: bool = True,
) -> list[dict[str, Any]]:
    if raw_choices is None:
        return []
    if not isinstance(raw_choices, Sequence) or isinstance(raw_choices, (str, bytes)):
        raise _bad_request("invalid_choices", "choices must be an array of choice objects")
    out: list[dict[str, Any]] = []
    seen: set[str] = set()
    for idx, ch in enumerate(raw_choices):
        if not isinstance(ch, Mapping):
            raise _bad_request("invalid_choices", f"choices[{idx}] must be an object")
        cid = str(ch.get("id") or ch.get("value") or "").strip()
        label = str(ch.get("label") or "").strip()
        consequence = str(ch.get("consequence") or "").strip()
        if not cid or not label or not consequence:
            raise _bad_request(
                "invalid_choices",
                f"choices[{idx}] requires non-empty id, label, and consequence",
            )
        if cid in seen:
            continue
        seen.add(cid)
        entry: dict[str, Any] = {
            "id": cid,
            "label": _redact(label) if redact_text else label,
            "value": str(ch.get("value") or cid).strip(),
            "consequence": _redact(consequence) if redact_text else consequence,
        }
        if ch.get("cost_estimate") is not None and str(ch["cost_estimate"]).strip():
            raw_cost = str(ch["cost_estimate"]).strip()
            entry["cost_estimate"] = _redact(raw_cost) if redact_text else raw_cost
        is_rec = bool(ch.get("recommended")) or (recommended_choice_id is not None and cid == recommended_choice_id)
        if is_rec:
            entry["recommended"] = True
        raw_action = str(ch.get("choice_action") or "").strip().lower()
        if raw_action:
            if raw_action not in VALID_CHOICE_ACTIONS:
                raise _bad_request(
                    "invalid_choice_action",
                    f"choices[{idx}].choice_action must be one of {sorted(VALID_CHOICE_ACTIONS)}",
                )
            entry["choice_action"] = raw_action
        else:
            entry["choice_action"] = "archive" if cid.lower() == "archive" else "release"
        out.append(entry)
    return out


_normalize_ask_choices = normalize_ask_choices


def _build_legacy_human_request_projection(
    *,
    ask_kind: str,
    question: str,
    title: str,
    situation: str,
    tried: str,
    why_human: str,
    if_skipped: str | None,
    unblock_effect: str | None,
    archive_effect: str | None,
    recommended_choice_id: str | None,
    choices: list[dict[str, Any]],
    context: dict[str, Any],
) -> dict[str, Any]:
    interaction_map = {
        "decision": "reply",
        "approval": "approval",
        "pr_approval": "approval",
        "physical_step": "physical",
        "user_terminal": "user_terminal",
        "free_text": "reply",
    }
    unblock_s = unblock_effect or "resume card with your decision"
    archive_s = archive_effect or "drop this card without executing"
    action_line = f"{question} (Unblock = {unblock_s}; archive = {archive_s}.)"
    hr: dict[str, Any] = {
        "ask_kind": ask_kind,
        "title": title,
        "question": question,
        "action": action_line,
        "situation": situation,
        "tried": tried,
        "why_human": why_human,
        "interaction": interaction_map.get(ask_kind, "reply"),
        "scope": title,
        "evidence": f"Situation: {situation}\nTried: {tried}",
        "unblock_effect": unblock_s,
        "archive_effect": archive_s,
    }
    if if_skipped:
        hr["if_skipped"] = if_skipped
    if recommended_choice_id:
        hr["recommended_choice_id"] = recommended_choice_id
    if choices:
        hr["choices"] = choices
    if context:
        hr["context"] = context
    return hr


def _resolve_env(env: Mapping[str, str] | None, src_env: Mapping[str, str] | None) -> Mapping[str, str]:
    if env is not None:
        return env
    return src_env or {}


def _resolve_lease_fence(
    tid: str,
    default_tid: str,
    eff_env: Mapping[str, str],
) -> tuple[bool, str, str, tuple[str, str] | None]:
    from hermes_cli import kanban_aurora_tools as kat

    run_id, lease_tok = kat._lease_creds(tid, default_tid, eff_env)
    leased = bool(run_id and lease_tok)
    fence_pair = (parse_uuid_pair(run_id, lease_tok) or (run_id, lease_tok)) if leased else None
    return leased, run_id, lease_tok, fence_pair


def _submit_ask_human_hold_or_block(
    cli: Any,
    tid: str,
    *,
    actor: str,
    leased: bool,
    run_id: str,
    lease_tok: str,
    sid: str,
    question: str,
    choices: list[dict[str, Any]],
    legacy_hr: dict[str, Any],
    hold_payload: dict[str, Any],
) -> dict[str, Any]:
    ak = _ak()
    resp: dict[str, Any] | None = None
    try:
        resp = _cp_request(
            cli,
            "POST",
            f"/v1/cards/{urllib.parse.quote(tid, safe='')}/holds",
            body=hold_payload,
        )
        ak.invalidate_kanban_cache(tid)
    except (ak.AuroraKanbanError, ControlPlaneError) as exc:
        if exc.status != 404 or _is_domain_not_found_404(exc):
            raise
        resp = None

    if resp is not None:
        return resp
    if leased:
        block_body: dict[str, Any] = {
            "lease_token": lease_tok,
            "block_kind": "needs_input",
            "question": question,
            "choices": choices,
            "human_request": legacy_hr,
        }
        if sid:
            block_body["session_id"] = sid
        resp = _cp_request(
            cli,
            "POST",
            f"/v1/leases/{urllib.parse.quote(run_id, safe='')}/block",
            body=block_body,
        )
        ak.invalidate_kanban_cache(tid)
        return resp
    return _cp_patch_card(
        cli,
        tid,
        {
            "status": "blocked",
            "block_kind": "needs_input",
            "blocking_question": question,
            "blocking_choices": choices,
            "human_request": legacy_hr,
        },
        actor=actor,
    )


def tool_ask_human(
    a: dict[str, Any],
    *,
    cli: Any,
    tid: str,
    default_tid: str,
    actor: str,
    env: Mapping[str, str] | None = None,
    src_env: Mapping[str, str] | None = None,
) -> str:
    """Dispatch ``kanban_ask_human`` to ``POST /v1/cards/{tid}/holds`` (with 404 fallback to ``/block``)."""
    from hermes_cli import kanban_aurora_tools as kat

    eff_env = _resolve_env(env, src_env)
    if not tid:
        return json.dumps({"ok": False, "source": "aurora", "error": "task_id is required"})

    ask_kind = str(a.get("ask_kind") or "").strip().lower()
    if ask_kind not in VALID_ASK_KINDS:
        return json.dumps({
            "ok": False,
            "source": "aurora",
            "status": 400,
            "error": f"ask_kind must be one of {sorted(VALID_ASK_KINDS)}",
        })

    required_text: dict[str, str] = {}
    for req_field in ("title", "situation", "tried", "why_human"):
        val = str(a.get(req_field) or "").strip()
        if not val:
            return json.dumps({"ok": False, "source": "aurora", "status": 400, "error": f"{req_field} is required"})
        required_text[req_field] = _redact(val)

    title = required_text["title"]
    situation = required_text["situation"]
    tried = required_text["tried"]
    why_human = required_text["why_human"]
    raw_q = str(a.get("question") or "").strip()
    question = _redact(raw_q) if raw_q else title
    if_skipped = _redact_opt(a.get("if_skipped"))
    rec_id = str(a.get("recommended_choice_id") or "").strip() or None
    unblock_eff = _redact_opt(a.get("unblock_effect"))
    archive_eff = _redact_opt(a.get("archive_effect"))

    raw_ctx = a.get("context")
    if raw_ctx is not None and not isinstance(raw_ctx, Mapping):
        return json.dumps({"ok": False, "source": "aurora", "status": 400, "error": "context must be an object"})
    context = _redact_dict(raw_ctx) if isinstance(raw_ctx, Mapping) and raw_ctx else {}

    choices = normalize_ask_choices(a.get("choices"), recommended_choice_id=rec_id, redact_text=True)
    if ask_kind not in NO_CHOICE_REQUIRED_ASK_KINDS and len(choices) < 2:
        raise _bad_request(
            "missing_choices",
            f"ask_kind={ask_kind!r} requires at least 2 structured choices (each with id, label, and consequence); "
            "use ask_kind='free_text' or 'physical_step' only when discrete options do not apply",
        )
    hold_kind = "human_physical_step" if ask_kind in ("physical_step", "user_terminal") else "human_decision"

    legacy_hr = _build_legacy_human_request_projection(
        ask_kind=ask_kind,
        question=question,
        title=title,
        situation=situation,
        tried=tried,
        why_human=why_human,
        if_skipped=if_skipped,
        unblock_effect=unblock_eff,
        archive_effect=archive_eff,
        recommended_choice_id=rec_id,
        choices=choices,
        context=context,
    )

    optional_meta = {
        k: v
        for k, v in (
            ("if_skipped", if_skipped),
            ("recommended_choice_id", rec_id),
            ("unblock_effect", unblock_eff),
            ("archive_effect", archive_eff),
        )
        if v is not None
    }
    ask_obj: dict[str, Any] = {
        "ask_kind": ask_kind,
        "question": question,
        "title": title,
        "situation": situation,
        "tried": tried,
        "why_human": why_human,
        "choices": choices,
        "context": context,
        **optional_meta,
    }
    hold_payload: dict[str, Any] = {
        "kind": hold_kind,
        "question": question,
        "choices": choices,
        "ask": ask_obj,
        "ask_kind": ask_kind,
        "title": title,
        "situation": situation,
        "tried": tried,
        "why_human": why_human,
        "context": context,
        "details": {"human_request": legacy_hr},
        "actor": actor,
        **optional_meta,
    }

    sid = str(kat._current_session_id(eff_env) or "").strip()
    if sid:
        hold_payload["session_id"] = sid

    leased, run_id, lease_tok, fence_pair = _resolve_lease_fence(tid, default_tid, eff_env)
    if fence_pair is not None:
        hold_payload["expected_run_id"], hold_payload["lease_token"] = fence_pair

    resp = _submit_ask_human_hold_or_block(
        cli,
        tid,
        actor=actor,
        leased=leased,
        run_id=run_id,
        lease_tok=lease_tok,
        sid=sid,
        question=question,
        choices=choices,
        legacy_hr=legacy_hr,
        hold_payload=hold_payload,
    )
    kat._stamp_landed(cli, tid, resp, kind="blocked", actor=actor)
    if leased:
        write_run_exit_envelope("blocked", summary=question, env=eff_env)
    return json.dumps({"ok": True, "source": "aurora", "task_id": tid, **resp})


def _build_cp_wait_request_body(
    normalized_wait: Mapping[str, Any],
    *,
    deadline_at: str,
    check_every_seconds: int | None,
    note: str | None,
    watch: bool | None,
    wake_check: str,
    actor: str,
    session_id: str | None,
    uuid_fence: tuple[str, str] | None,
    extra_predicate: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    kind = str(normalized_wait["kind"])
    body: dict[str, Any] = {
        "kind": kind,
        "wake_deadline_at": deadline_at,
        "actor": actor,
    }
    if uuid_fence is not None:
        body["expected_run_id"], body["lease_token"] = uuid_fence
    if session_id:
        body["session_id"] = session_id
    eff_note = note if note is not None else normalized_wait.get("note")
    if eff_note:
        body["note"] = _redact(eff_note)[:600]
    if wake_check:
        body["wake_check"] = wake_check
    if check_every_seconds is not None:
        body["wake_every_seconds"] = check_every_seconds
    if normalized_wait.get("target"):
        body["target"] = str(normalized_wait["target"]).strip()

    kind_fields, predicate = _extract_wait_kind_fields_and_predicate(normalized_wait, kind=kind)
    if watch is not None:
        predicate["watch"] = bool(watch)
    if check_every_seconds is not None:
        predicate["check_every_seconds"] = check_every_seconds
    if isinstance(extra_predicate, Mapping) and extra_predicate:
        predicate.update(extra_predicate)
    if predicate:
        body["predicate"] = predicate

    body.update(kind_fields)
    return body


def sync_card_metadata_after_wait(
    cli: Any,
    tid: str,
    resp: dict[str, Any],
    meta_sync: Mapping[str, Any],
    *,
    actor: str,
) -> dict[str, Any]:
    """CAS-sync card-scoped metadata keys (e.g. ``watch``) after ``POST /v1/cards/{tid}/waits``."""
    if not meta_sync:
        return resp
    ak = _ak()
    resp_card = resp.get("card") if isinstance(resp, Mapping) else None
    resp_ver = resp_card.get("version") if isinstance(resp_card, Mapping) else None
    patch_fields: dict[str, Any] = {"metadata": dict(meta_sync)}
    has_ver = type(resp_ver) is int and resp_ver >= 0
    if has_ver:
        patch_fields["expected_version"] = resp_ver
    try:
        patch_res = _cp_patch_card(cli, tid, patch_fields, actor=actor)
    except (ak.AuroraKanbanError, ControlPlaneError) as exc:
        if has_ver and exc.status == 409:
            return resp
        raise
    if isinstance(patch_res, Mapping) and isinstance(patch_res.get("card"), Mapping):
        return {**resp, "card": patch_res["card"]}
    return resp


def tool_wait(
    a: dict[str, Any],
    *,
    cli: Any,
    tid: str,
    default_tid: str,
    actor: str,
    env: Mapping[str, str] | None = None,
    src_env: Mapping[str, str] | None = None,
) -> str:
    """Dispatch ``kanban_wait`` to ``POST /v1/cards/{tid}/waits``.

    Never posts noisy ``Scheduled: ...`` comments.
    """
    ak = _ak()
    from hermes_cli import aurora_actionability_stamp as stamp
    from hermes_cli import kanban_aurora_tools as kat

    eff_env = _resolve_env(env, src_env)
    if not tid:
        return json.dumps({"ok": False, "source": "aurora", "error": "task_id is required"})
    raw_wait = a.get("wait")
    if not isinstance(raw_wait, Mapping):
        return json.dumps({"ok": False, "source": "aurora", "status": 400, "error": "wait object is required"})

    deadline_at = parse_iso_deadline(a.get("deadline_at"), field_name="deadline_at")
    eff_wc = clean_wake_check(a.get("wake_check") or raw_wait.get("wake_check"))
    if eff_wc:
        reject_ephemeral_wake_check(eff_wc, env=eff_env)
    normalized_wait = dict(
        normalize_and_validate_wait(raw_wait=raw_wait, wake_check=eff_wc, until=deadline_at, env=eff_env)
    )
    if normalized_wait["kind"] not in CP_WAITS_ENDPOINT_KINDS:
        raise _bad_request("invalid_wait_kind", f"kanban_wait does not support kind {normalized_wait['kind']!r}")
    raw_pred = normalized_wait.get("predicate")
    pred_clock_only = (
        raw_pred.get("clock_only")
        if isinstance(raw_pred, Mapping) and isinstance(raw_pred.get("clock_only"), bool)
        else None
    )
    if isinstance(a.get("clock_only"), bool):
        clock_only = a["clock_only"]
    elif pred_clock_only is not None:
        clock_only = pred_clock_only
    else:
        clock_only = bool(normalized_wait["kind"] in CLOCK_WAIT_KINDS)
    cp_wait = project_cp_schedule_wait(
        normalized_wait,
        eff_wc=eff_wc,
        clock_only=clock_only,
        tid=tid,
    )

    check_every = _pos_int(a.get("check_every_seconds"))
    if a.get("check_every_seconds") is not None and check_every is None:
        raise _bad_request("invalid_check_every", "check_every_seconds must be a positive integer")

    note = _redact_opt(a.get("note") or cp_wait.get("note"))
    watch = a.get("watch") if isinstance(a.get("watch"), bool) else None
    sid = str(kat._current_session_id(eff_env) or "").strip() or None
    leased, _run_id, _lease_tok, fence_pair = _resolve_lease_fence(tid, default_tid, eff_env)

    now_s = int(datetime.now(UTC).timestamp())
    deadline_rec = stamp.policy("scheduled", kind="scheduled", now=now_s, wake_at=stamp.epoch(deadline_at))
    extra_pred: dict[str, Any] = {"clock_only": bool(clock_only), "awaiting": None}
    if deadline_rec is not None:
        extra_pred[stamp.KEY] = deadline_rec
    wait_body = _build_cp_wait_request_body(
        cp_wait,
        deadline_at=deadline_at,
        check_every_seconds=check_every,
        note=note,
        watch=watch,
        wake_check=eff_wc,
        actor=actor,
        session_id=sid,
        uuid_fence=fence_pair,
        extra_predicate=extra_pred,
    )
    resp = _cp_request(cli, "POST", f"/v1/cards/{urllib.parse.quote(tid, safe='')}/waits", body=wait_body)
    ak.invalidate_kanban_cache(tid)

    resp_card = resp.get("card") if isinstance(resp, Mapping) else None
    resp_meta = resp_card.get("metadata") if isinstance(resp_card, Mapping) and isinstance(resp_card.get("metadata"), Mapping) else {}
    if watch is not None and resp_meta.get("watch") is not bool(watch):
        resp = sync_card_metadata_after_wait(cli, tid, resp, {"watch": bool(watch)}, actor=actor)
    elif watch is None and resp_meta.get("watch") is True:
        resp = sync_card_metadata_after_wait(cli, tid, resp, {"watch": False}, actor=actor)

    if leased:
        write_run_exit_envelope(
            "scheduled",
            summary=note or f"Waiting on {cp_wait['kind']}",
            retry_after_at=deadline_at,
            env=eff_env,
        )
    return json.dumps({"ok": True, "source": "aurora", "task_id": tid, **resp})


def tool_depend_on(
    a: dict[str, Any],
    *,
    cli: Any,
    tid: str,
    default_tid: str,
    actor: str,
    env: Mapping[str, str] | None = None,
    src_env: Mapping[str, str] | None = None,
) -> str:
    """Link prerequisite cards via ``card_dependencies`` and release any active worker lease into dependency wait."""
    ak = _ak()
    from hermes_cli import kanban_aurora_tools as kat

    eff_env = _resolve_env(env, src_env)
    if not tid:
        return json.dumps({"ok": False, "source": "aurora", "error": "task_id is required"})
    raw_prereqs = a.get("prerequisite_card_ids")
    if not isinstance(raw_prereqs, Sequence) or isinstance(raw_prereqs, (str, bytes)):
        return json.dumps({
            "ok": False,
            "source": "aurora",
            "status": 400,
            "error": "prerequisite_card_ids must be a non-empty array of card IDs",
        })
    prereqs = list(dict.fromkeys(str(cid).strip() for cid in raw_prereqs if str(cid).strip()))
    if not prereqs:
        return json.dumps({
            "ok": False,
            "source": "aurora",
            "status": 400,
            "error": "prerequisite_card_ids must contain at least one card ID",
        })
    if tid in prereqs:
        return json.dumps({
            "ok": False,
            "source": "aurora",
            "status": 400,
            "error": f"card {tid} cannot depend on itself",
        })

    leased, run_id, lease_tok, _fence_pair = _resolve_lease_fence(tid, default_tid, eff_env)
    if leased:
        card_rec = kat._get_card_record(cli, tid)
        cur_run = str(card_rec.get("current_run_id") or "").strip()
        if card_rec.get("status") != "running" or cur_run != run_id:
            raise ak.AuroraKanbanError(
                409,
                f"run {run_id} no longer holds {tid} (status={card_rec.get('status')!r}, current_run_id={cur_run or None!r})",
                detail={"code": "stale_lease_token"},
            )

    note = _redact_opt(a.get("note")) or ""
    dep_summary = note or f"Waiting on prerequisite card(s): {', '.join(prereqs)}"

    last_link_res: dict[str, Any] = {}
    for prereq_id in prereqs:
        last_link_res = _cp_add_dependency(cli, tid, prereq_id)

    final_resp: dict[str, Any] = last_link_res
    if leased:
        linked_card = last_link_res.get("card") if isinstance(last_link_res, Mapping) else None
        all_already_done = (
            isinstance(linked_card, Mapping)
            and "unmet_dependencies" in linked_card
            and int(linked_card.get("unmet_dependencies") or 0) == 0
        )
        if all_already_done:
            final_resp = _cp_request(
                cli,
                "POST",
                f"/v1/leases/{urllib.parse.quote(run_id, safe='')}/release",
                body={"lease_token": lease_tok, "reason": dep_summary, "outcome": "released"},
            )
        else:
            final_resp = _cp_request(
                cli,
                "POST",
                f"/v1/leases/{urllib.parse.quote(run_id, safe='')}/block",
                body={
                    "lease_token": lease_tok,
                    "block_kind": "dependency",
                    "question": dep_summary,
                    "choices": [],
                },
            )
        ak.invalidate_kanban_cache(tid)
        write_run_exit_envelope("scheduled", summary=dep_summary, env=eff_env)

    kat._stamp_link(cli, tid, final_resp, actor=actor)
    card_out = final_resp.get("card") if isinstance(final_resp, Mapping) else None
    return json.dumps({
        "ok": True,
        "source": "aurora",
        "task_id": tid,
        "prerequisite_card_ids": prereqs,
        "card": card_out,
    })
