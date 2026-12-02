"""Regression tests for Aurora red NEEDS YOU panel ask projection."""
from __future__ import annotations

if not __name__.startswith("tests."): raise ImportError("Use scripts/run_tests.sh; unittest discovery bypasses test isolation")  # unittest-discovery guard

import time

from hermes_cli import aurora_kanban as ak
from hermes_cli import aurora_kanban_panel as akp
from hermes_cli.kanban_open_asks import card_is_open_human_ask


def test_aurora_panel_human_request_preserves_title_and_avoids_duplicated_boilerplate() -> None:
    """Unstructured Aurora red asks keep card title as headline, avoid repeating sentence 1, and lift the real ask."""
    card = {
        "id": "t_rollout_a3",
        "title": "worker-core-rollout: worker-a3 is more than 2 h behind core main",
        "status": "blocked",
        "block_kind": "needs_input",
        "red": True,
        "blocking_question": (
            "worker-a3 was explicitly switched from main to realign/upstream-v2 at 03:34:43 UTC; "
            "its core-update timer is disabled. Confirm with the realignment owner whether to preserve "
            "this runtime or restore main tracking and the timer."
        ),
        "blocking_choices": [],
        "metadata": {"aurora_native": True},
    }
    hr = ak._aurora_panel_human_request(card)
    assert hr is not None
    assert hr["action"] == card["title"]
    assert hr["question"] == card["blocking_question"]
    assert hr["scope"] == (
        "worker-a3 was explicitly switched from main to realign/upstream-v2 at 03:34:43 UTC; "
        "its core-update timer is disabled."
    )
    assert hr["why_human"] == (
        "Only you can: confirm with the realignment owner whether to preserve "
        "this runtime or restore main tracking and the timer."
    )
    assert hr["interaction"] == "reply"
    assert "choices" not in hr
    assert card_is_open_human_ask(card["status"], card["block_kind"], hr) is True


def test_aurora_panel_human_request_circuit_breaker_choices_titleless_and_question_first() -> None:
    """Choices + imperative sentence extract cleanly, title-less and question-first asks never repeat sentence 1."""
    cb_card = {
        "id": "t_cb_1",
        "title": "Repair Wave 1 PR #1296 independent review findings; re-review and bb-land",
        "status": "blocked",
        "block_kind": "human",
        "red": True,
        "blocking_question": (
            "Circuit breaker tripped: card reached max comments (25/25). "
            "Review thread for agent spiral and override (retry/raise_caps to extend comments), release, or archive."
        ),
        "blocking_choices": [
            {"id": "retry", "label": "Approve & extend caps (retry)"},
            {"id": "release", "label": "Release with guidance"},
            {"id": "archive", "label": "Archive"},
        ],
        "metadata": {},
    }
    hr = ak._aurora_panel_human_request(cb_card)
    assert hr is not None
    assert hr["action"] == cb_card["title"]
    assert hr["scope"] == "Circuit breaker tripped: card reached max comments (25/25)."
    assert hr["why_human"].startswith("Only you can: review thread for agent spiral")
    assert hr["interaction"] == "approval"
    assert len(hr["choices"]) == 3
    assert card_is_open_human_ask(cb_card["status"], cb_card["block_kind"], hr) is True

    titleless = {
        "id": "t_notitle_1",
        "title": "",
        "status": "blocked",
        "block_kind": "needs_input",
        "red": True,
        "blocking_question": (
            "Hub now serves Aurora-primary on :9149. "
            "Need either a pre-cutover capture or approval to retire this obsolete SQLite task."
        ),
        "blocking_choices": [],
        "metadata": {},
    }
    hr2 = ak._aurora_panel_human_request(titleless)
    assert hr2 is not None
    assert hr2["action"] == "Hub now serves Aurora-primary on :9149."
    assert hr2["scope"] == "Need either a pre-cutover capture or approval to retire this obsolete SQLite task."
    assert not hr2["scope"].startswith(hr2["action"])

    q_first = {
        "id": "t_qfirst_1",
        "title": "Approve rollout",
        "status": "blocked",
        "block_kind": "human",
        "red": True,
        "blocking_question": "Promote v2.4 to production? All canary checks passed.",
        "blocking_choices": [
            {"id": "yes", "label": "Promote"},
            {"id": "no", "label": "Hold"},
        ],
        "metadata": {},
    }
    hr4 = ak._aurora_panel_human_request(q_first)
    assert hr4 is not None
    assert hr4["action"] == "Promote v2.4 to production?"
    assert hr4["scope"] == "All canary checks passed."
    assert hr4["why_human"] == "Only you can: choose an option below to unblock this card."


def test_aurora_panel_human_request_edge_cases_abbrevs_past_tense_lists_headings_and_truncation() -> None:
    """Handles e.g./i.e., past-tense facts, colonless headings, list questions, >200-char truncation, and empty fields."""
    # 1. e.g. / i.e. must not split mid-sentence
    abbrev_card = {
        "id": "t_abbrev_1",
        "title": "Branch policy",
        "status": "blocked",
        "block_kind": "needs_input",
        "red": True,
        "blocking_question": "worker-a3 is off main. Confirm branch policy (i.e. keep pinned or revert).",
        "blocking_choices": [],
        "metadata": {},
    }
    hr_ab = ak._aurora_panel_human_request(abbrev_card)
    assert hr_ab is not None
    assert hr_ab["scope"] == "worker-a3 is off main."
    assert hr_ab["why_human"] == "Only you can: confirm branch policy (i.e. keep pinned or revert)."

    titleless_eg = {
        "id": "t_abbrev_2",
        "title": "",
        "status": "blocked",
        "block_kind": "needs_input",
        "red": True,
        "blocking_question": "Keep host (E.g. worker-a3) pinned. Confirm choice.",
        "blocking_choices": [],
        "metadata": {},
    }
    hr_eg = ak._aurora_panel_human_request(titleless_eg)
    assert hr_eg is not None
    assert hr_eg["action"] == "Keep host (E.g. worker-a3) pinned."
    assert hr_eg["scope"] == "Confirm choice."

    # 2. Past-tense factual statements ("Confirmed...", "Reviewed...") must not be misclassified as asks
    past_tense = {
        "id": "t_past_1",
        "title": "Disk alert on worker-a3",
        "status": "blocked",
        "block_kind": "needs_input",
        "red": True,
        "blocking_question": "Build failed on worker-a3. Confirmed the disk is 99% full.",
        "blocking_choices": [],
        "metadata": {},
    }
    hr_pt = ak._aurora_panel_human_request(past_tense)
    assert hr_pt is not None
    assert hr_pt["scope"] == "Build failed on worker-a3. Confirmed the disk is 99% full."
    assert hr_pt["why_human"] == "Only you can: review and unblock or rescope this card."

    # 3. Colonless Markdown headings (## Situation / ## Options) stay intact with newlines
    colonless_md = {
        "id": "t_md_1",
        "title": "",
        "status": "blocked",
        "block_kind": "needs_input",
        "red": True,
        "blocking_question": "## Situation\nTwo rollout paths.\n## Options\nA) Keep pin.\nB) Return to main.",
        "blocking_choices": [],
        "metadata": {},
    }
    hr_md = ak._aurora_panel_human_request(colonless_md)
    assert hr_md is not None
    assert hr_md["action"] == "Card t_md_1 needs input"
    assert hr_md["scope"] == colonless_md["blocking_question"]

    # 4. Numbered/bulleted question lists preserve newlines for brief.extract_questions
    list_card = {
        "id": "t_list_1",
        "title": "Pinning questions",
        "status": "blocked",
        "block_kind": "needs_input",
        "red": True,
        "blocking_question": "Need input on two items:\n1. Should we keep worker-a3 pinned?\n2. Should we disable the timer?",
        "blocking_choices": [],
        "metadata": {},
    }
    hr_list = ak._aurora_panel_human_request(list_card)
    assert hr_list is not None
    assert hr_list["action"] == "Pinning questions"
    assert hr_list["scope"] == list_card["blocking_question"]

    # 5. Long (>200 char) sentence 1 on titleless card retains full text in scope instead of dropping tail
    long_s1 = "Observed " + ("very long diagnostic detail " * 10).strip() + "."
    long_card = {
        "id": "t_long_1",
        "title": "",
        "status": "blocked",
        "block_kind": "needs_input",
        "red": True,
        "blocking_question": f"{long_s1} Confirm whether to retire this task.",
        "blocking_choices": [],
        "metadata": {},
    }
    hr_long = ak._aurora_panel_human_request(long_card)
    assert hr_long is not None
    assert len(hr_long["action"]) <= 200
    assert not hr_long["action"].endswith(" ")
    assert long_s1 in hr_long["scope"]
    assert hr_long["why_human"] == "Only you can: confirm whether to retire this task."

    # 6. Empty / whitespace-only title and question still satisfy required human_request fields
    empty_card = {
        "id": "t_empty_1",
        "title": "   ",
        "status": "blocked",
        "block_kind": "needs_input",
        "red": True,
        "blocking_question": "   ",
        "blocking_choices": [],
        "metadata": {},
    }
    hr_empty = ak._aurora_panel_human_request(empty_card)
    assert hr_empty is not None
    assert hr_empty["action"] == "Card t_empty_1 needs input"
    assert hr_empty["scope"] == "Card t_empty_1 needs input"
    assert card_is_open_human_ask(empty_card["status"], empty_card["block_kind"], hr_empty) is True

    # 7. Linear-time regex check (no quadratic newline backtracking)
    t0 = time.monotonic()
    assert akp._STRUCTURED_BRIEF_RE.search("\n" * 4000) is None
    assert (time.monotonic() - t0) < 0.2
