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

from hermes_cli.aurora_kanban_common import (
    current_session_id as _current_session_id,
    redact_dict as _redact_dict,
    redact_opt as _redact_opt,
    redact_text as _redact,
    resolve_lease_fence as _resolve_lease_fence,
    stamp_landed as _stamp_landed,
    stamp_link as _stamp_link,
)
from hermes_cli.control_plane import ControlPlaneError
from hermes_cli.run_exit_envelope import write_run_exit_envelope

VALID_ASK_KINDS: frozenset[str] = frozenset(
    {"decision", "approval", "physical_step", "user_terminal", "pr_approval", "free_text"}
)
VALID_HUMAN_AUTHORITY_REASONS: frozenset[str] = frozenset(
    {
        "physical_auth_or_hardware",
        "spend_over_threshold",
        "irreversible_external_publication",
        "product_ux_direction",
        "security_boundary_approval",
        "vetter_exhausted_failsafe",
        "pipeline_down_oob",
    }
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
        "github_pr_merged",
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
        "github_pr_merged",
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
    "github_pr_merged": ("repo", "pr_number"),
    "github_pr_checks": ("repo", "pr_number", "git_sha"),
    "github_run": ("gh_run_id", "repo", "git_sha"),
    "merge_queue": ("repo", "pr_number", "git_sha", "gh_run_id"),
    "release_sha": ("git_sha", "repo"),
    "git_ancestor": ("repo", "git_sha", "branch", "pr_number"),
    "named_probe": ("probe_name", "repo"),
}

_STALE_WAIT_REASON_RE = re.compile(
    r"(?:\bdeferred\b|\bquota\b|\btransient\s+auth\b|\bcooldown\b|^kanban_continue:)",
    re.IGNORECASE,
)


def _bad_request(code: str, message: str) -> Exception:
    from hermes_cli.aurora_kanban import AuroraKanbanError

    return AuroraKanbanError(400, message, detail={"code": code, "message": message})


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


def _optional_pr_number(data: Mapping[str, Any]) -> int | None:
    value = data.get("pr_number")
    if value is not None and _pos_int(value) is None:
        raise _bad_request("invalid_wait_target", "wait.pr_number must be an integer >= 1")
    return _pos_int(value)


def _validate_github_pr_merged_wait(data: Mapping[str, Any], _eff_wc: str) -> dict[str, Any]:
    raw_target = str(data.get("target") or data.get("ref") or "").strip()
    repo = str(data.get("repo") or "").strip()
    pr_num = _optional_pr_number(data)
    if raw_target:
        match = re.fullmatch(r"([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)#([1-9][0-9]*)", raw_target)
        if not match:
            raise _bad_request("invalid_wait_target", "github_pr_merged target must be owner/repo#N")
        target_repo, target_pr = match.group(1), int(match.group(2))
        if (repo and repo != target_repo) or (pr_num is not None and pr_num != target_pr):
            raise _bad_request("invalid_wait_target", "github_pr_merged target conflicts with repo/pr_number")
        repo, pr_num = target_repo, target_pr
    if not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", repo) or pr_num is None:
        raise _bad_request("missing_wait_target", "github_pr_merged requires repo and pr_number >= 1")
    return {"kind": "github_pr_merged", "repo": repo, "pr_number": pr_num, "target": f"{repo}#{pr_num}"}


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
    pr_num = _optional_pr_number(data)
    if pr_num is not None:
        out["pr_number"] = pr_num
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
    "github_pr_merged": _validate_github_pr_merged_wait,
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


def _build_cp_wait_predicate(
    source: Mapping[str, Any],
    *,
    eff_kind: str,
    body: Mapping[str, Any],
    watch: bool | None,
    check_every_seconds: int | None,
    extra_predicate: Mapping[str, Any] | None,
) -> dict[str, Any]:
    predicate: dict[str, Any] = {}
    if isinstance(source.get("predicate"), Mapping):
        predicate.update(_redact_dict(source["predicate"]))
        predicate.pop("wake_check", None)
    if eff_kind == "card_comment":
        for pkey in ("body_prefixes", "exclude_body_prefixes"):
            val = body.get(pkey) if pkey in body else source.get(pkey)
            if isinstance(val, list):
                predicate[pkey] = list(val)
    if isinstance(source.get("args"), Mapping) and source["args"]:
        predicate["args"] = _redact_dict(source["args"])
    for routing_k in ("gateway", "board"):
        if source.get(routing_k):
            predicate[routing_k] = str(source[routing_k]).strip()
    if watch is not None:
        predicate["watch"] = bool(watch)
    if check_every_seconds is not None:
        predicate["check_every_seconds"] = check_every_seconds
    if isinstance(extra_predicate, Mapping) and extra_predicate:
        predicate.update(extra_predicate)
    return predicate


def build_cp_wait_request_body(
    normalized_wait: Mapping[str, Any],
    *,
    deadline_at: str,
    check_every_seconds: int | None = None,
    note: str | None = None,
    watch: bool | None = None,
    replace_existing: bool = False,
    wake_check: str = "",
    clock_only: bool = False,
    tid: str = "",
    actor: str = "worker",
    session_id: str | None = None,
    uuid_fence: tuple[str, str] | None = None,
    extra_predicate: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Build a canonical Aurora CP ``CreateWaitPayload`` request body from a normalized wait."""
    raw_kind = str(normalized_wait.get("kind") or "").strip().lower()
    if tid and raw_kind in CARD_WAIT_KINDS and str(normalized_wait.get("target_card_id") or "").strip() == tid:
        raise _bad_request("self_card_wait", f"{raw_kind} wait target_card_id cannot equal card_id ({tid})")

    eff_kind, source = _resolve_cp_wait_kind_and_source(normalized_wait, eff_wc=wake_check, clock_only=clock_only)
    body: dict[str, Any] = {
        "kind": eff_kind,
        "wake_deadline_at": deadline_at,
        "actor": actor,
    }
    if uuid_fence is not None:
        body["expected_run_id"], body["lease_token"] = uuid_fence
    if session_id:
        body["session_id"] = session_id
    eff_note = note if note is not None else source.get("note")
    if eff_note:
        body["note"] = _redact(eff_note)[:600]
    if wake_check:
        body["wake_check"] = wake_check
    if check_every_seconds is not None:
        body["wake_every_seconds"] = check_every_seconds
    if watch is not None:
        body["watch"] = bool(watch)
    if replace_existing:
        body["replace_existing"] = True
    if source.get("target"):
        body["target"] = str(source["target"]).strip()

    for key in _CP_WAIT_KIND_FIELDS.get(eff_kind, ()):
        if key in source and source[key] is not None and source[key] != "":
            body[key] = source[key]

    predicate = _build_cp_wait_predicate(
        source,
        eff_kind=eff_kind,
        body=body,
        watch=watch,
        check_every_seconds=check_every_seconds,
        extra_predicate=extra_predicate,
    )
    if predicate:
        body["predicate"] = predicate
    return body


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


def _resolve_env(env: Mapping[str, str] | None, src_env: Mapping[str, str] | None) -> Mapping[str, str]:
    if env is not None:
        return env
    return src_env or {}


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
    """Dispatch ``kanban_ask_human`` to ``POST /v1/cards/{tid}/holds``."""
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

    authority_reason = str(a.get("human_authority_reason") or "").strip()
    if authority_reason not in VALID_HUMAN_AUTHORITY_REASONS:
        return json.dumps({
            "ok": False,
            "source": "aurora",
            "status": 400,
            "code": "missing_human_authority_reason",
            "error": f"human_authority_reason must be one of {sorted(VALID_HUMAN_AUTHORITY_REASONS)}",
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
        "actor": actor,
        "human_authority_reason": authority_reason,
    }

    sid = str(_current_session_id(eff_env) or "").strip()
    if sid:
        hold_payload["session_id"] = sid

    leased, _run_id, _lease_tok, fence_pair = _resolve_lease_fence(tid, default_tid, eff_env)
    if fence_pair is not None:
        hold_payload["expected_run_id"], hold_payload["lease_token"] = fence_pair

    resp = cli.create_hold(tid, hold_payload)
    _stamp_landed(cli, tid, resp, kind="blocked", actor=actor)
    if leased:
        write_run_exit_envelope("blocked", summary=question, env=eff_env)
    return json.dumps({"ok": True, "source": "aurora", "task_id": tid, **resp})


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
    from hermes_cli import aurora_actionability_stamp as stamp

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

    check_every = _pos_int(a.get("check_every_seconds"))
    if a.get("check_every_seconds") is not None and check_every is None:
        raise _bad_request("invalid_check_every", "check_every_seconds must be a positive integer")

    note = _redact_opt(a.get("note") or normalized_wait.get("note"))
    watch = a.get("watch") if isinstance(a.get("watch"), bool) else None
    sid = str(_current_session_id(eff_env) or "").strip() or None
    leased, _run_id, _lease_tok, fence_pair = _resolve_lease_fence(tid, default_tid, eff_env)
    replace_existing = (not leased) or (a.get("replace_existing") is True)

    now_s = int(datetime.now(UTC).timestamp())
    deadline_rec = stamp.policy("scheduled", kind="scheduled", now=now_s, wake_at=stamp.epoch(deadline_at))
    extra_pred: dict[str, Any] = {"clock_only": bool(clock_only), "awaiting": None}
    if deadline_rec is not None:
        extra_pred[stamp.KEY] = deadline_rec
    wait_body = build_cp_wait_request_body(
        normalized_wait,
        deadline_at=deadline_at,
        check_every_seconds=check_every,
        note=note,
        watch=watch,
        replace_existing=replace_existing,
        wake_check=eff_wc,
        clock_only=clock_only,
        tid=tid,
        actor=actor,
        session_id=sid,
        uuid_fence=fence_pair,
        extra_predicate=extra_pred,
    )
    from hermes_cli.worker_child_settlement import bridge_advertised, child_settlement

    receipted_wait = bridge_advertised(eff_env)
    if receipted_wait:
        # This exact receipt is historical; never follow it with an unfenced
        # metadata PATCH that could mutate a successor run's card. CP commits
        # the wait's watch projection atomically with its receipt instead.
        if not leased or tid != eff_env.get("HERMES_CONTROL_PLANE_CARD_ID"):
            raise RuntimeError("child wait settlement scope unavailable")
        resp = child_settlement(cli.base_url, _run_id, "wait", wait_body, env=eff_env)
        if resp is None:
            raise RuntimeError("child wait settlement bridge unresolved")
        cli._invalidate_cache(tid)
    else:
        resp = cli.create_wait(tid, wait_body)

    if leased:
        write_run_exit_envelope(
            "scheduled",
            summary=note or f"Waiting on {wait_body['kind']}",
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
        detail = cli.get_card_detail(tid)
        card_rec = detail.get("card") if isinstance(detail.get("card"), dict) else detail
        cur_run = str(card_rec.get("current_run_id") or "").strip()
        if card_rec.get("status") != "running" or cur_run != run_id:
            raise ControlPlaneError(
                f"run {run_id} no longer holds {tid} (status={card_rec.get('status')!r}, current_run_id={cur_run or None!r})",
                status=409,
                detail={"code": "stale_lease_token"},
            )

    note = _redact_opt(a.get("note")) or ""
    dep_summary = note or f"Waiting on prerequisite card(s): {', '.join(prereqs)}"

    last_link_res: dict[str, Any] = {}
    for prereq_id in prereqs:
        last_link_res = cli.add_dependency(tid, prereq_id)

    final_resp: dict[str, Any] = last_link_res
    if leased:
        linked_card = last_link_res.get("card") if isinstance(last_link_res, Mapping) else None
        all_already_done = (
            isinstance(linked_card, Mapping)
            and "unmet_dependencies" in linked_card
            and int(linked_card.get("unmet_dependencies") or 0) == 0
        )
        if all_already_done:
            final_resp = cli.lease_release(run_id, lease_tok, reason=dep_summary, outcome="released")
        else:
            final_resp = cli.lease_block(
                run_id,
                lease_tok,
                block_kind="dependency",
                question=dep_summary,
                choices=[],
            )
        write_run_exit_envelope("scheduled", summary=dep_summary, env=eff_env)

    _stamp_link(cli, tid, final_resp, actor=actor)
    card_out = final_resp.get("card") if isinstance(final_resp, Mapping) else None
    return json.dumps({
        "ok": True,
        "source": "aurora",
        "task_id": tid,
        "prerequisite_card_ids": prereqs,
        "card": card_out,
    })
