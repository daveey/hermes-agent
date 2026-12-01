"""Producer-side exact-head review deduplication and review-vs-implementation classification.

Prevents duplicate review cards for the exact same (repo, PR, head SHA) across custom or missing
idempotency keys without weakening any policy-required review (new head SHA, request_changes
re-review, or explicit needs_full_review are always allowed) and without sweeping/archiving cards.
"""
from __future__ import annotations

import json
import re
import sqlite3
from typing import Any, NamedTuple, Optional

_PULL_RE = re.compile(r"https?://github\.com/(?P<repo>[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)/pull/(?P<pr>\d+)", re.IGNORECASE)
_SHA40_RE = re.compile(r"\b([0-9a-f]{40})\b")
_OPEN_STATUSES = ("todo", "ready", "running", "review", "blocked", "triage", "scheduled")

# Titles/bodies that are remediation/implementation/fix work mentioning "review", not review executions.
_IMPL_PREFIX_RE = re.compile(
    r"^\s*(?:\[[^\]]+\]\s*)?(?:fix|repair|implement|add|refactor|migrate|clean\s*up|update|wire|remediate|"
    r"address\s+review|apply\s+review|land|ship|deploy|enroll|cut\s+non-ship)\b",
    re.IGNORECASE,
)
_REVIEW_ASSIGNMENT_RE = re.compile(
    r"\b(?:independent\s+(?:exact-head\s+)?review|delta\s+review|full\s+review|review\s+(?:pr|pull\s+request|#\d+)|"
    r"exact-head\s+review|code\s+review\s+of|review\s+of\s+https?://github\.com/)",
    re.IGNORECASE,
)


class ReviewTarget(NamedTuple):
    repo: str
    pr: int
    sha: str

    @property
    def pr_url(self) -> str:
        return f"https://github.com/{self.repo}/pull/{self.pr}"

    @property
    def canonical_key(self) -> str:
        return canonical_review_key(self.repo, self.pr, self.sha)


def canonical_review_key(repo: str, pr: int, sha: str) -> str:
    """Canonical idempotency key for an exact-head PR review."""
    return f"review:{repo.strip().lower()}#{int(pr)}:{sha.strip().lower()}"


def is_genuine_review_card(title: Optional[str], body: Optional[str]) -> bool:
    """True when a card is an actual review execution rather than an implementation/remediation card
    whose title happens to contain the word 'review'."""
    t = (title or "").strip()
    b = (body or "").strip()
    if _IMPL_PREFIX_RE.search(t):
        return False
    if _REVIEW_ASSIGNMENT_RE.search(t) or _REVIEW_ASSIGNMENT_RE.search(b[:1200]):
        return True
    return bool(re.match(r"^\s*(?:\[[^\]]+\]\s*)?review\b", t, re.IGNORECASE))


def extract_review_target(title: Optional[str], body: Optional[str]) -> Optional[ReviewTarget]:
    """Extract an unambiguous exact-head (repo, pr, sha40) target for a genuine review card.

    Returns None for implementation/remediation cards, cards without a GitHub PR URL, or cards
    mentioning multiple distinct 40-hex SHAs (ambiguous head target).
    """
    if not is_genuine_review_card(title, body):
        return None
    text = f"{title or ''}\n{body or ''}"
    pulls = {(m.group("repo").lower(), int(m.group("pr"))) for m in _PULL_RE.finditer(text)}
    if len(pulls) != 1:
        return None
    shas = {m.group(1).lower() for m in _SHA40_RE.finditer(text)}
    if len(shas) != 1:
        return None
    repo, pr = next(iter(pulls))
    sha = next(iter(shas))
    return ReviewTarget(repo=repo, pr=pr, sha=sha)


def _latest_run_metadata(conn: sqlite3.Connection, task_id: str) -> dict[str, Any]:
    row = conn.execute(
        "SELECT metadata FROM task_runs WHERE task_id = ? ORDER BY id DESC LIMIT 1",
        (task_id,),
    ).fetchone()
    if not row or not row[0]:
        return {}
    try:
        parsed = json.loads(row[0]) if isinstance(row[0], str) else row[0]
        return parsed if isinstance(parsed, dict) else {}
    except (TypeError, ValueError):
        return {}


def find_existing_review(
    conn: sqlite3.Connection,
    repo: str,
    pr: int,
    sha: str,
    *,
    include_approved: bool = True,
) -> Optional[dict[str, Any]]:
    """Find an open or already-approved review card covering the exact same (repo, pr, sha).

    Never matches a different head SHA, an archived card, or a completed review whose verdict was
    ``request_changes`` (re-reviews after changes are always permitted).
    """
    target = ReviewTarget(repo=repo.strip().lower(), pr=int(pr), sha=sha.strip().lower())
    key = target.canonical_key
    placeholders = ",".join("?" for _ in _OPEN_STATUSES)
    rows = conn.execute(
        f"SELECT id, title, body, status, idempotency_key FROM tasks WHERE status IN ({placeholders}, 'done')",
        _OPEN_STATUSES,
    ).fetchall()
    for row in rows:
        tid = row["id"]
        status = row["status"]
        idem = (row["idempotency_key"] or "").strip().lower()
        same_target = idem == key
        if not same_target:
            extracted = extract_review_target(row["title"], row["body"])
            same_target = extracted == target
        if status in _OPEN_STATUSES and same_target:
            return {"task_id": tid, "status": status, "reason": "open_exact_head_review"}
        if status == "done" and include_approved:
            meta = _latest_run_metadata(conn, tid)
            if (
                meta.get("verdict") == "approve"
                and str(meta.get("reviewed_sha") or "").strip().lower() == target.sha
                and str(meta.get("reviewed_pr") or "").strip().lower() == target.pr_url.lower()
            ):
                return {"task_id": tid, "status": status, "reason": "already_approved_exact_head"}
    return None


def guard_duplicate_review(
    conn: sqlite3.Connection,
    title: Optional[str],
    body: Optional[str],
    *,
    allow_full_rereview: bool = False,
) -> Optional[dict[str, Any]]:
    """Producer-side check before filing a review card.

    Returns the existing review match dict if creating a new review would duplicate an open or
    already-approved review for the exact same (repo, pr, sha40); returns None if creation should
    proceed. Explicit ``allow_full_rereview=True`` (e.g. ``needs_full_review`` after blockers)
    always permits creation.
    """
    if allow_full_rereview:
        return None
    target = extract_review_target(title, body)
    if target is None:
        return None
    return find_existing_review(conn, target.repo, target.pr, target.sha, include_approved=True)
