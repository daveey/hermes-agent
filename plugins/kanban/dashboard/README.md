# Kanban dashboard board reads

When Aurora Kanban is enabled, `GET /api/plugins/kanban/board` selects its
owner using the same resolved database identity as the SQLite write fence.
Only the Aurora-owned default database (including symlink/hardlink aliases)
is read remotely. Explicit nondefault boards and scratch database pins retain
local reads, including the existing explicit-intent versus machine pin-first
precedence. This change does not reroute the other dashboard endpoints.

The Aurora read requires CP's `order=id_asc` / `after` / `next_cursor` capability
(CP PR #470). Every page includes terminal cards and carries no status filter.
Tenant/workflow/archive display filters apply after traversal, so status changes
cannot shift the unread tail. Queue columns sort by priority descending then
creation time ascending; done history sorts by completion descending, null last,
then ID descending. The default `done_limit=80` returns the most recent matching
done cards; `done_limit=0` explicitly returns full done history. Other nonnegative
integer limits are supported; invalid/negative limits return 422 before reading.
`done_total` counts all matching done cards and `done_truncated` reports omitted
history, alongside the done column's `total` and `omitted` fields. This display
limit applies after filters and does not shorten or cache the cursor traversal.
Archive membership remains uncapped. The same display limit and metadata apply
to local SQLite boards.
Cancelled CP cards appear only with archived cards, with `status=archived` and
`aurora_status=cancelled` retaining the original terminal state.

This is a live traversal, not a cross-request transactional snapshot. Cards
inserted behind the cursor or deleted during the read may differ from a later
refresh. Continuously present cards cannot be skipped by earlier deletion,
status changes or mutable priority/timestamp ordering. There are at most 200
pages of at most 500 cards; an unfinished scan, unsupported/malformed cursor,
nonadvancing ID or remote failure is an error, never a successful partial board,
an OFFSET retry, a stale successful board replay or a local SQLite fallback.
Concurrent identical HTTP requests can still share their in-flight read.

`source=aurora` identifies this inventory. `latest_event_id=0` is the existing
sentinel, not an Aurora feed watermark or a SQLite event cursor. This change
does not implement event delivery, initialize/backfill history, alter physical
session transport, or prove that a running server has deployed the new code.
Deploy CP cursor support before the core consumer; the incident owner retains
hub rollout and live canary acceptance.
