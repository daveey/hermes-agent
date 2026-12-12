"""Model-facing tool schemas for first-class structural Kanban holds, waits, and dependencies (v1)."""
from __future__ import annotations

from typing import Any

ASK_KIND_ENUM: list[str] = [
    "decision",
    "approval",
    "physical_step",
    "user_terminal",
    "pr_approval",
    "free_text",
]

# Mirrors control-plane ``HumanAuthorityReason`` (Phase 2 caller migration).
HUMAN_AUTHORITY_REASON_ENUM: list[str] = [
    "physical_auth_or_hardware",
    "spend_over_threshold",
    "irreversible_external_publication",
    "product_ux_direction",
    "security_boundary_approval",
    "vetter_exhausted_failsafe",
    "pipeline_down_oob",
]

CHOICE_ACTION_ENUM: list[str] = [
    "release",
    "retry",
    "archive",
    "keep_parked",
    "select_value",
]

WAIT_KIND_ENUM: list[str] = [
    "timer",
    "clock",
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
]

STRUCTURAL_WAIT_OBJECT_SCHEMA: dict[str, Any] = {
    "type": "object",
    "description": (
        "Typed structural wait condition. Non-clock waits (ci, deploy, card/card_state, github_pr_checks, "
        "github_pr_merged, github_run, merge_queue, release_sha, git_ancestor, named_probe) require explicit target / target fields; "
        "wake_check is never regex-parsed to infer wait targets."
    ),
    "required": ["kind"],
    "additionalProperties": False,
    "properties": {
        "kind": {
            "type": "string",
            "enum": WAIT_KIND_ENUM,
            "description": "Canonical wait kind. github_pr_merged waits for merged=true, independent of branch.",
        },
        "target": {
            "type": "string",
            "minLength": 1,
            "description": "Explicit wait target identifier (e.g. 'owner/repo#123', deploy target URL/host, or card ID).",
        },
        "target_card_id": {
            "type": "string",
            "minLength": 1,
            "description": "Target card ID for card_state / card_comment waits.",
        },
        "until_statuses": {
            "type": "array",
            "items": {"type": "string"},
            "description": "Target card statuses that satisfy a card_state wait (e.g. ['done']).",
        },
        "from_statuses": {
            "type": "array",
            "items": {"type": "string"},
            "description": "Statuses the target card must transition away from to satisfy a card_state wait.",
        },
        "author_kinds": {
            "type": "array",
            "items": {"type": "string", "enum": ["human", "agent", "system"]},
            "description": "Comment author kinds that satisfy a card_comment wait.",
        },
        "body_prefixes": {
            "type": "array",
            "items": {"type": "string", "minLength": 1},
            "description": "Optional comment body prefixes that satisfy a card_comment wait.",
        },
        "exclude_body_prefixes": {
            "type": "array",
            "items": {"type": "string", "minLength": 1},
            "description": "Optional comment body prefixes ignored by a card_comment wait.",
        },
        "repo": {
            "type": "string",
            "description": "GitHub repository 'owner/repo' for GitHub/CI/merge_queue/git_ancestor/release_sha waits.",
        },
        "pr_number": {
            "type": "integer",
            "minimum": 1,
            "description": "Pull request number for github_pr_merged, github_pr_checks or merge_queue; optional on git_ancestor to test actual merge-commit ancestry on the requested branch.",
        },
        "git_sha": {
            "type": "string",
            "description": "Commit SHA for release_sha, git_ancestor, merge_queue, or CI waits.",
        },
        "branch": {
            "type": "string",
            "description": "Target branch name for git_ancestor waits (defaults to main).",
        },
        "gh_run_id": {
            "type": "integer",
            "minimum": 1,
            "description": "GitHub Actions workflow run ID for github_run waits.",
        },
        "probe_name": {
            "type": "string",
            "description": "Registered probe identifier for named_probe waits.",
        },
        "args": {
            "type": "object",
            "description": "Optional structured parameters for the wait predicate / named probe.",
        },
        "predicate": {
            "type": "object",
            "description": "Optional wait-scoped predicate fields (e.g. after_comment_id for card_comment waits).",
        },
    },
}


def build_structural_tool_schemas(
    schema_fn: Any,
    prop_fn: Any,
    desc_task_id_default: str,
) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any]]:
    """Build ``(KANBAN_ASK_HUMAN_SCHEMA, KANBAN_WAIT_SCHEMA, KANBAN_DEPEND_ON_SCHEMA)``."""
    ask_human_schema = schema_fn(
        "kanban_ask_human",
        (
            "Place a typed structural human hold on this card and end the worker run. "
            "Use when only the human owner can make a decision, grant approval, or perform a physical/OS step. "
            "Creates a typed card_holds row + structured session_asks entry with actionable choices and consequences."
        ),
        {
            "task_id": prop_fn("string", desc_task_id_default),
            "ask_kind": {
                "type": "string",
                "enum": ASK_KIND_ENUM,
                "description": "Category of human ask ('decision', 'approval', 'physical_step', 'user_terminal', 'pr_approval', 'free_text').",
            },
            "title": {"type": "string", "minLength": 1, "description": "Concise one-line headline shown in Inbox and card header."},
            "question": prop_fn("string", "Optional explicit question prompt (defaults to title when omitted)."),
            "situation": {"type": "string", "minLength": 1, "description": "Current verified state and context leading to this ask."},
            "tried": {"type": "string", "minLength": 1, "description": "What the agent already checked or attempted before asking."},
            "why_human": {"type": "string", "minLength": 1, "description": "Why the agent cannot resolve this autonomously."},
            "human_authority_reason": {
                "type": "string",
                "enum": HUMAN_AUTHORITY_REASON_ENUM,
                "description": (
                    "The owner-only authority boundary that makes this ask legitimately human: "
                    "physical_auth_or_hardware, spend_over_threshold, irreversible_external_publication, "
                    "product_ux_direction, security_boundary_approval. Ordinary technical decisions are not human authority."
                ),
            },
            "if_skipped": prop_fn("string", "What happens if this ask is deferred or skipped."),
            "recommended_choice_id": prop_fn("string", "ID of the recommended option in choices, if applicable."),
            "unblock_effect": prop_fn("string", "Exact effect of unblocking/releasing this hold."),
            "archive_effect": prop_fn("string", "Exact effect of archiving this card."),
            "choices": {
                "type": "array",
                "description": (
                    "Structured decision buttons with explicit consequences "
                    "(at least 2 choices required for decision, approval, and pr_approval asks)."
                ),
                "items": {
                    "type": "object",
                    "required": ["id", "label", "consequence"],
                    "additionalProperties": False,
                    "properties": {
                        "id": {"type": "string", "minLength": 1},
                        "label": {"type": "string", "minLength": 1},
                        "consequence": {"type": "string", "minLength": 1},
                        "cost_estimate": {"type": "string"},
                        "recommended": {"type": "boolean"},
                        "choice_action": {"type": "string", "enum": CHOICE_ACTION_ENUM},
                    },
                },
            },
            "context": {
                "type": "object",
                "description": "Optional machine-readable context links/refs (PR URL, commit SHA, host, metrics).",
            },
        },
        ["ask_kind", "title", "situation", "tried", "why_human", "human_authority_reason"],
    )

    wait_schema = schema_fn(
        "kanban_wait",
        (
            "Park this card on a typed structural wait and release the worker run. "
            "Supports timer, card_state, card_comment, github_pr_checks, github_run, merge_queue, "
            "release_sha, git_ancestor, named_probe, ci, and deploy without posting noisy schedule comments."
        ),
        {
            "task_id": prop_fn("string", desc_task_id_default),
            "wait": STRUCTURAL_WAIT_OBJECT_SCHEMA,
            "deadline_at": {
                "type": "string",
                "minLength": 1,
                "description": "Required ISO-8601 wake deadline / backstop timestamp with timezone (e.g. '2026-12-02T21:00:00Z').",
            },
            "check_every_seconds": {
                "type": "integer",
                "minimum": 30,
                "description": "Optional poll cadence in seconds when a poll check is attached.",
            },
            "wake_check": prop_fn(
                "string",
                "Optional shell poll execution command (exit 0 = ready, 1 = waiting). Requires explicit non-clock wait.kind + wait.target.",
            ),
            "note": prop_fn("string", "Optional concise human-readable note stored on the wait record (never spammed as a comment)."),
            "watch": prop_fn("boolean", "True when this wait is a passive background watch that should not hold the parent chat open."),
            "replace_existing": prop_fn(
                "boolean",
                "If true, cancel any currently active waiting waits on this card and replace them with this wait.",
            ),
        },
        ["wait", "deadline_at"],
    )

    depend_on_schema = schema_fn(
        "kanban_depend_on",
        (
            "Link prerequisite cards and release this worker run into dependency wait. "
            "The card automatically promotes to ready once all prerequisites in card_dependencies finish."
        ),
        {
            "task_id": prop_fn("string", desc_task_id_default),
            "prerequisite_card_ids": {
                "type": "array",
                "minItems": 1,
                "items": {"type": "string", "minLength": 1},
                "description": "Non-empty list of prerequisite card IDs that must finish before this card resumes.",
            },
            "note": prop_fn("string", "Optional note describing what output is needed from the prerequisite card(s)."),
        },
        ["prerequisite_card_ids"],
    )

    return ask_human_schema, wait_schema, depend_on_schema
