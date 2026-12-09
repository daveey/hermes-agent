---
title: Kanban delivery quality
---

Run `hermes kanban stats --quality --since 30d` against Aurora, or add `--json`
for the complete response and metric definitions. `--since` accepts positive days
or hours (maximum 366 days); default 30d. A global `--board` selects one lane.
Ordinary local `kanban stats` retains status/assignee counts.

The cohort is currently done cards completed in the window, grouped by their
current lane and standing `project_inbox_*` owner (other chats form a null group).
First-pass percentage means no retained explicit requested-changes verdict among
those completed cards, not proof that every card was reviewed. Returns/card uses
that same completed-card denominator. Run IDs deduplicate mirrored evidence.
Infrastructure failures are not review verdicts. Blocks and human escalations
count retained lifecycle evidence. Median time to review is created-to-first-review
entry/verdict; only observed cards participate. Post-approval fix-ups are reported
only from explicit retained `post_approval_fixup_commits` metadata (count or commit
list). Unknown evidence remains unknown, with coverage counts, not a zero.
No remote GitHub queries run during aggregation.

When a user explicitly reacts to concierge-routed work, record the stated verdict:
`hermes kanban verdict TASK accepted|changed|dropped --note 'stated reaction'`.
This atomically merges `metadata.user_verdict` and `metadata.user_verdict_note`
without changing lifecycle state or replacing unrelated metadata. Never prompt for
a verdict or infer acceptance from silence, agent completion or automatic merge.

The nightly rework-to-pitfall job is not part of this feature.
