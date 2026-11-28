# P2 semantic choices over the immutable P0 manifest

This ledger is **P2 reducer acceptance**, not consumer cutover, live deployment or P4 drafting.
`scenarios.json` remains unchanged. `test_p0_semantic_board.py` enumerates its exact 17 IDs,
materializes each in disposable full-schema boards and a real SessionDB, and executes
`collect → unified reducer → SessionStateStore → persisted readback`. It asserts the chosen
answer, exact counts/pips/categories, current ask bindings, dependency closure, and stable revision.
`p0_semantic_board.py` records raw collected inputs, board events, board identity and actual output.
Request-provider I/O is injected; real ActionStore + registered adapter composition is separately
exercised by the companion user-steps collector/legacy-provider tests. These are different proofs.

## Chosen answers and why

Each ordinary row has count 1 only in its listed section; all other counts are 0. The dependency
parent is retained in `cards`, linked=false, and does not inflate displayed counts. Runtime scenarios
have no cards. `turn_failed` has no rows/pips. Pips retain the row's wait category and the triage
attention marker. No fixture invents a resolution; own-request resolution/re-block controls live in
`test_session_state_unified.py` and the real user-steps composition tests.

| P0 ID | Header / stripe | Row / blocked_on | Colour/category | Chosen rule versus P0 disagreement |
|---|---|---|---|---|
| running_card | waiting / none | waiting / unknown | blue, no live category | Lifecycle alone is not a live executor; withdraw stripe authority instead of presenting v1 Running. |
| human_brief | needs_you / stuck | needs_you / human | red | Bound canonical current request supplies one answer for header and panel, rather than v1 dot background. |
| human_no_brief | needs_you / stuck | needs_you / human | red | Preserve current request and exact buttons. P4 owns missing-brief drafting/invariant; this fixture does not claim it exists. |
| waiting_card | waiting / external | waiting / card | blue/card | Declared producer and qualified dependency are retained; parent running lifecycle alone remains execution-unknown. |
| waiting_ci | waiting / external | waiting / ci | light blue/ci | Same classified external producer drives stripe, row and pip, not legacy generic waiting. |
| waiting_clock | waiting / waiting | waiting / agent | blue, no ETA/category | Immutable P0 has only a clock description, **no due timestamp**. Retain declared window without fabricating a canonical clock/ETA; complete clock/timer fixtures are separate. |
| waiting_deploy | waiting / external | waiting / deploy | purple/deploy | Same producer projection; no independent stripe classifier. |
| triage_599 | waiting / waiting | waiting / agent | blue/agent | Strictly more than 600 seconds is required for operational red. |
| triage_600 | waiting / waiting | waiting / agent | blue/agent | Equality is not overdue. |
| triage_601 | stuck / stuck | stuck / agent | red, triage_overdue | Operational attention, not a fabricated human ask. P4 resolution-drafting remains downstream. |
| stale_replica | waiting / none | waiting / unknown | blue, last_wait_kind=agent | Retain last known running category; withdraw live authority and avoid stale amber attention. |
| unblocked_after_block | waiting / none | ready / unknown | blue, no live category | Ready without admission evidence cannot assert capacity contention; old block is not a current ask. |
| reblocked | needs_you / stuck | needs_you / human | red | New block episode restores the current request, never inherits a previous answer. |
| done | done / done | done / null | green | Confirmed linked history stays visible even though v1 active obligations intentionally exclude it. |
| subagent_running | running / waiting | running runtime | blue | Fresh persisted child observation is live; outer header no longer disagrees with panel Running. |
| process_running | waiting / none | waiting runtime | blue, unknown evidence | P0 has no run identity; registry presence cannot certify a live executor. |
| turn_failed | attention / attention | no row | amber | Preserve turn failure at the header even when no card exists; no invented card/ask. |

All three human cases require their own `p0-<scenario>` request ID, revision 1, and exact
`small`/`broad` choice IDs; they are not bound by option position. Each card's absent resolution and
one-request cardinality are asserted. Other cases have no asks. `waiting_card` additionally checks
its exact owner-qualified parent and parent unknown authority.

## Reader defect exposed by composed acceptance

The P0 `done` case initially failed: `collect_parts(card_rows=True)` correctly returns **active
obligations**, so feeding only those rows to the graph silently dropped completed history.
V2 now reads linked done/archived rows through the same owner-qualified production selector,
separately from v1. A history read failure is explicit unknown coverage and cannot certify done;
recovery restores the history. Unrelated chat history is excluded. No v1 selection was widened.

## Paired classification shadow

The companion mods `plugins/session-panel/tests/test_session_state_board_shadow.py` now
compares all17 plus five resolution variants from the exact collector call used by the
persisted store. Exact changed-leaf allowlists include reasons; unknown additions, null
versus absent, binding changes and row reorder are rejected. This is classifier-boundary
shadow, not independent legacy Feed I/O or native UI proof. Its shared-parent variant
exposed missing choice/time on resolved group text; `test_shared_resolution_copy.py`
covers label/action/fallback and wire/display variants after the fix.

## Proof boundaries still open

The all17 and shadow suites do not substitute for the remaining clause mutation audit,
paired-head canonical publication, independent review and required CI. Historical panel replay remains
immutable and separate. P3 owns all-surface same-rev rendering and poll removal; P4 owns red-row brief
invariant/drafting, action endpoint and history fan-out. Native timing and 24-hour reconciliation are
not claimed here.
