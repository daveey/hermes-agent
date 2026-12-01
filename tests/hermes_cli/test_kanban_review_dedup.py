"""Unit tests for producer-side exact-head review deduplication and review-title classification."""
from __future__ import annotations

import json
import pytest

from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_connect as kbc
from hermes_cli import kanban_review_dedup as dedup

SHA_A = "a" * 40
SHA_B = "b" * 40
PR_URL = "https://github.com/daveey/hermes-mods/pull/4300"


@pytest.fixture
def board_conn(tmp_path, monkeypatch):
    home = tmp_path / ".hermes"
    home.mkdir(parents=True)
    monkeypatch.setenv("HERMES_HOME", str(home))
    kb.init_db()
    with kbc.connect_closing() as conn:
        yield conn


def test_classifies_implementation_cards_with_review_in_title_as_non_review():
    assert not dedup.is_genuine_review_card(
        "Fix push-guard review reply gate F3-F5",
        f"Repair {PR_URL} at {SHA_A}",
    )
    assert not dedup.is_genuine_review_card(
        "Implement review-contract metadata check",
        f"Implementation for {PR_URL} {SHA_A}",
    )
    assert not dedup.is_genuine_review_card(
        "Cut non-ship review-titled work: review share 21.9% vs 7% target",
        "Audit producers and fix duplicate review cards.",
    )
    assert dedup.is_genuine_review_card(
        "Independent exact-head review of PR #4300",
        f"Review {PR_URL} at head {SHA_A}.",
    )
    assert dedup.is_genuine_review_card(
        "Review PR #4300",
        f"Independent review of {PR_URL} ({SHA_A}).",
    )


def test_extract_review_target_rejects_ambiguous_or_non_review_cards():
    t = dedup.extract_review_target(
        "Review PR #4300",
        f"Independent exact-head review of {PR_URL} at {SHA_A}.",
    )
    assert t == dedup.ReviewTarget(repo="daveey/hermes-mods", pr=4300, sha=SHA_A)
    assert t.canonical_key == f"review:daveey/hermes-mods#4300:{SHA_A}"

    # Multiple distinct SHAs -> ambiguous -> do not suppress.
    assert dedup.extract_review_target(
        "Delta review PR #4300",
        f"Delta review of {PR_URL} from {SHA_A} to {SHA_B}.",
    ) is None

    # Implementation card mentioning the PR -> not a review card.
    assert dedup.extract_review_target(
        "Fix review feedback on PR #4300",
        f"Address review comments on {PR_URL} at {SHA_A}.",
    ) is None


def test_guard_blocks_duplicate_open_review_across_custom_or_missing_keys(board_conn):
    first = kb.create_task(
        board_conn,
        title="Review PR #4300",
        body=f"Independent exact-head review of {PR_URL} at {SHA_A}.",
        assignee="default",
        idempotency_key="custom-key-one",
    )
    hit = dedup.guard_duplicate_review(
        board_conn,
        title="Independent exact-head review of PR #4300",
        body=f"Please review {PR_URL} head {SHA_A}.",
    )
    assert hit == {"task_id": first, "status": "ready", "reason": "open_exact_head_review"}

    # Different head SHA is ALWAYS allowed (policy requires exact-head fresh review).
    assert dedup.guard_duplicate_review(
        board_conn,
        title="Independent exact-head review of PR #4300",
        body=f"Please review {PR_URL} head {SHA_B}.",
    ) is None

    # Explicit full re-review override is ALWAYS allowed.
    assert dedup.guard_duplicate_review(
        board_conn,
        title="Independent exact-head review of PR #4300",
        body=f"Please review {PR_URL} head {SHA_A}.",
        allow_full_rereview=True,
    ) is None


def test_guard_blocks_duplicate_after_exact_head_approval_but_allows_after_request_changes(board_conn):
    # Case 1: request_changes completed -> re-review MUST be allowed.
    rc_id = kb.create_task(
        board_conn,
        title="Review PR #4300",
        body=f"Independent exact-head review of {PR_URL} at {SHA_A}.",
        assignee="default",
    )
    with kb.write_txn(board_conn):
        board_conn.execute("UPDATE tasks SET status='done' WHERE id=?", (rc_id,))
        board_conn.execute(
            "INSERT INTO task_runs (task_id, profile, status, started_at, ended_at, outcome, metadata) "
            "VALUES (?, 'default', 'done', 100, 200, 'completed', ?)",
            (rc_id, json.dumps({"verdict": "request_changes", "reviewed_sha": SHA_A, "reviewed_pr": PR_URL})),
        )
    assert dedup.guard_duplicate_review(
        board_conn,
        title="Review PR #4300",
        body=f"Independent exact-head review of {PR_URL} at {SHA_A}.",
    ) is None

    # Case 2: exact-head approval already recorded -> duplicate review blocked.
    app_id = kb.create_task(
        board_conn,
        title="Review PR #4300 round 2",
        body=f"Independent exact-head review of {PR_URL} at {SHA_A}.",
        assignee="default",
    )
    with kb.write_txn(board_conn):
        board_conn.execute("UPDATE tasks SET status='done' WHERE id=?", (app_id,))
        board_conn.execute(
            "INSERT INTO task_runs (task_id, profile, status, started_at, ended_at, outcome, metadata) "
            "VALUES (?, 'default', 'done', 300, 400, 'completed', ?)",
            (app_id, json.dumps({"verdict": "approve", "reviewed_sha": SHA_A, "reviewed_pr": PR_URL})),
        )
    hit = dedup.guard_duplicate_review(
        board_conn,
        title="Review PR #4300 duplicate",
        body=f"Independent exact-head review of {PR_URL} at {SHA_A}.",
    )
    assert hit == {"task_id": app_id, "status": "done", "reason": "already_approved_exact_head"}


def test_overlap_check_refuses_duplicate_exact_head_review_and_honors_override(board_conn):
    from hermes_cli import kanban_overlap as overlap
    first = kb.create_task(
        board_conn,
        title="Review PR #4300",
        body=f"Independent exact-head review of {PR_URL} at {SHA_A}.",
        assignee="default",
        idempotency_key="custom-key-1",
    )
    refusal, _ = overlap.check(
        board_conn,
        {"body": f"Review {PR_URL} at {SHA_A}", "idempotency_key": "custom-key-2"},
        courier=False,
        title="Independent exact-head review of PR #4300",
        session_id=None,
        self_tid=None,
        parents=[],
    )
    assert refusal is not None
    payload = json.loads(refusal)
    assert payload["error"] == "duplicate_exact_head_review"
    assert payload["existing_task_id"] == first

    # Explicit distinct_from override permits intentional full re-review.
    ok, _ = overlap.check(
        board_conn,
        {"body": f"Review {PR_URL} at {SHA_A}", "distinct_from": [first], "distinct_reason": "needs_full_review"},
        courier=False,
        title="Independent exact-head review of PR #4300",
        session_id=None,
        self_tid=None,
        parents=[],
    )
    assert ok is None
