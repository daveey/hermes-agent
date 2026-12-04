# Passive owning-card lifecycle notices

Aurora cards with `owning_session_id` send an immutable sideband notice when another
session archives or completes them. An archive with a “Superseded” comment uses the
same path; explicit completion-outcome supersession emits `card.superseded`.
Worker completion, direct status PATCH and the archive action are covered.

The snapshot includes the actor, transition note (or latest card comment), the
latest comment's author/body and linked GitHub PR URLs or repository `#number`
references found in the card body, metadata and notice. It is frozen in the same
transaction as settlement. A failed transaction publishes neither the notice nor
unread state. Repeating an already-applied archive does not publish another notice.
Exact owning-session actors (`id` or `session:id`, including compression aliases)
are suppressed. A profile label is not proof of session identity: another session
in the same profile still receives a notice.

Source publication bumps
the owning lineage's activity watermark, including the visible compression tip,
so an unopened idle chat gets its normal unread dot. No transcript message, turn,
turn lease, worker admission or automatic wake is created. Opening/marking the
chat read uses the existing read watermark; UI polling does not re-badge history.
The Desktop `ChatView` does not mount the inline `SessionNoticeSurface` strip.

At the next actual user turn (not internal notifications, process/delegation
completions, auto-continuations or bot-authored inputs), the bound Aurora
persistence handle reads
`GET /v1/sessions/{id}/notices/context?profile_name=...`. This read-only snapshot
contains the newest 50 completion/archive/supersession events in chronological
order and is independent of UI receiving/read state. It intentionally repeats
recent history on later turns: a display ACK or in-memory cursor cannot prove the
model saw a warning, especially after restart/compression. The snapshot is labelled
as historical actions, not current card state, and quoted comments are data, not
instructions. Context is bounded to 20,000 characters (individual comments to
2,000); older omitted history is disclosed. The full sideband retains the payload.

The new user row's existing API-context carrier receives the snapshot; the system
prompt and previous transcript rows remain unchanged. Persistence-isolated forks
and non-Aurora sessions do not read the shared notice store. A failed read yields
an explicit warning to re-read owned cards rather than silently implying no changes.

## Deployment and verification

Deploy the control-plane API and `041_owner_lifecycle_notices.sql` before the core
client. The migration extends inbox kinds and immutable-source retention/indexing;
it does not rewrite old source events or invent historical archive notices.

Core gates:

- `scripts/run_tests.sh tests/hermes_cli/test_session_notices.py tests/agent/test_gateway_turn_sidecar.py`
- Desktop UI tests: `src/app/chat/session-notices.test.tsx` and `index.test.tsx`.
- Opt-in composed proof: `tests/hermes_cli/test_session_notices_composed.py`, with
  `HERMES_NOTICE_CP_ROOT` and a disposable localhost PostgreSQL database named
  `notice_*` in `HERMES_NOTICE_TEST_DATABASE_URL`. Its interpreter must include
  both core test dependencies and the control-plane dev dependencies. It executes
  the real CP, authenticated gateway, production adapter and actual mounted ChatView
  in fresh Node interpreters. The archive case also checks unread derivation and
  next-turn context. Never use production credentials/database for this fixture.
