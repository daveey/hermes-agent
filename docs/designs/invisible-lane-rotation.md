# Invisible lane rotation: one background compaction, lane-shaped briefs

Status: approved design (David, 2026-12-09). Scheduled in the `hermes` lane. The build cards are
listed at the end.

## Problem

Lane chats (`repopt: <Lane>`) are long-running owner sessions. They own Kanban cards, receive
"Discuss in Lane Chat" turns, and run unattended. Today two background systems watch the same chat
as its context fills up, and neither handles lanes well:

| | Core prepared compaction | `session-rotate` plugin (hermes-mods) |
|---|---|---|
| Code | `agent/prepared_compaction.py`, config `compression.prepare_ahead` (on) | `plugins/session-rotate/`, `desktop-plugins/session-rotate/` |
| Trigger | Turn loop, within 12% of the compaction threshold | Desktop poll, only while the session is focused |
| Output | Generic summary, framed `REFERENCE ONLY` | Five-part handoff brief on disk + banner |
| Effect | In-place context swap; same session; lineage-followed if the id changes | New chat `<Title> (Cont.)`, visible handoff message, old chat archived |
| Lanes | Works unattended, but the summary is lossy | Breaks lanes (below) |

So a busy chat near its limit pays for **two** background LLM summaries. It ends up with either the
generic one, when compaction fires, or a new chat, when someone clicks Rotate.

The ways rotation breaks lanes:

1. **The lane loses its chat.** Lane-chat lookup matches titles: `plugins/inbox/lane_controls.py`
   (`_find_lane_session`, around line 502) and `desktop-plugins/inbox/plugin.js` (around lines 2951
   and 3368). `repopt: Hermes (Cont.)` normalizes to `hermescont`, which doesn't match. The next
   "Discuss in Lane Chat" creates a duplicate lane chat. "Keep parent" leaves the work in the old,
   full chat.
2. **Unattended lanes never rotate.** `checkSession` returns unless the session is focused in
   Desktop, and unattended mode is a per-browser opt-in.
3. **Queued messages are lost.** Desktop owns the queue, so rotating sends the queued turn to the
   archived chat.
4. **Everyone sees it:** banner, new title, a large handoff user message, an archived chat.

## Goal

A lane chat is one stable thing: one session id, one title, one card owner, one queue. Its context
is refreshed in the background with a high-quality working brief, and nobody notices.

## Design

### 1. One background mechanism: core prepared compaction

Core `PreparedCompaction` is already the invisible rotation. It runs in the background, starts
ahead of the threshold, and swaps context in place at a turn boundary. We extend it instead of
running a second summarizer.

### 2. Generic core hook: plugins shape the compaction brief

Add a plugin hook to `VALID_HOOKS` (`hermes_cli/plugins.py`), with the working name
`on_compaction_brief`. It is generic and mentions no lane or plugin:

- **Called** once per compaction pass (prepared and synchronous), on the worker thread, before
  `_build_summary_prompt`. Kwargs: `session_id`, `platform`, `session_title`, `origin`
  (`prepared` | `sync`), `approx_tokens`, `threshold_tokens`.
- **Returns** `None` (no change) or a dict with any of these fields:
  - `instructions`: extra summary instructions (str, capped, for example at 4k chars). Appended to
    the summarizer prompt the way `focus_topic` is today.
  - `framing`: `"reference"` (default, current `REFERENCE ONLY` wrapper) or `"handoff"`. With
    `"handoff"` the summary is injected as the active working brief: Active Goal and Immediate Next
    Step are obligations, and verified completed work is not redone. Tool and safety framing stay
    unchanged.
  - `appendix`: fresh, non-LLM state text (str, capped) placed after the summary, for example an
    open-cards/branches/PRs snapshot. It is fetched at the moment the summary is adopted, not when
    preparation starts, so it is never stale.
  - `quiet`: bool. Suppresses the automatic compaction status line for this session (the same effect
    as `emit_automatic_compaction_status = False`).
- **Fail-open.** Any exception, timeout (for example 2s) or invalid field is logged as a
  `compaction_brief_hook_error` metric and ignored. Compaction always proceeds.
- **Redaction.** `instructions` and `appendix` go through the same `_redact_compaction_text` as
  `focus_topic`.

There are no per-plugin branches in core. This follows the plugins-never-touch-core rule.

### 3. Optional per-session trigger ratio

Lanes do better compacting earlier, with a smaller, cleaner brief, than at the global threshold. The
hook result may include `threshold_ratio` (0.5–1.0, a multiplier on the session's compaction
threshold). Core takes the minimum with the configured threshold and never exceeds it. The
prepare-ahead margin applies relative to the adjusted threshold.

### 4. `session-rotate` stops summarizing

- `session-rotate` registers `on_compaction_brief`. For lane sessions (`repopt:` title or a lane
  marker, using the existing `_is_daemon_or_inbox_session` / lane detection) it returns:
  `framing="handoff"`, `instructions=` the existing five-part handoff brief spec (Active Goal,
  Decisions & Constraints, Workspace/Branches/Cards, Done & Dead Ends, Immediate Next Step),
  `appendix=` a snapshot of open lane cards (CP `/v1/cards?lane=` owned by this session, with status
  and blocker) and the lane cap/throttle, `quiet=True`, and `threshold_ratio≈0.75`.
- Its own background summarizer (`stage_handoff` through `hermes-pool-llm`) and its threshold maths
  are removed for lane sessions. The Desktop banner never shows for lanes.
- For ordinary chats, Rotate stays a manual "start fresh chat" action. When a prepared summary
  exists it reuses that summary instead of paying for another LLM pass. Removing the extra background
  pass entirely for ordinary chats is a follow-up, decided after this ships.

### 5. Lane lookup ignores continuation suffixes (ship first)

Independent of everything above: lane-chat lookup in `lane_controls.py` and `inbox/plugin.js` strips
a trailing ` (Cont.)` / ` (Cont. N)` before normalizing, and prefers the newest non-archived match.
This immediately repairs chats that were already rotated (for example `repopt: relay (Cont.)`) and
prevents duplicate lane chats.

## Non-goals

- No change to session identity or lineage semantics in core.
- No new rotation path. Lanes never get a new session from rotation.
- No change to how non-lane chats compact automatically.

## Acceptance

1. Core: unit tests through the real compaction entry point (prepared + sync) cover: hook absent =
   byte-identical summary prompt; `instructions` and `appendix` included and redacted; `handoff`
   framing; `quiet` suppresses the status line; `threshold_ratio` clamped and only lowers the
   threshold; hook exception/timeout = fail-open plus a metric. Each test fails before the change.
2. Plugin: lane session gets the brief, non-lane gets `None`; no banner or rotation offer for lane
   sessions; lookup suffix tests in Python and JS.
3. Live (hub): a lane chat crosses the threshold while unattended. The session id and title are
   unchanged, no new chat or archived chat appears, the queued turn is delivered, the next turn's
   context starts with the handoff brief plus the card appendix, and there is exactly one background
   summary LLM call per compaction (no `session-rotate` `stage_handoff` call). Post the evidence on
   the acceptance card.

## Build cards (hermes lane)

1. hermes-mods: lane lookup ignores `(Cont.)` suffixes (independent; ships first).
2. Hermes core: `on_compaction_brief` hook + `threshold_ratio` + `handoff` framing + `quiet`.
3. hermes-mods: `session-rotate` provides the lane brief through the hook and drops its own
   summarizer and banner for lanes (after 2).
4. Live acceptance on hermes-hub (after 1 and 3).