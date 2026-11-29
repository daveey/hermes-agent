# Owner-directed release

In a card's owning interactive chat, type either:

```text
release t_0123456789abcdef
release t_0123456789abcdef with 3 more runs
```

The first form authorizes **10 additional runs**, irrespective of the operator CLI's configurable default. `please` and `card` are optional; identifiers must match the actual card. The current typed message must be the complete directive, not an example, quotation, bot notice or worker-authored text. No second user confirmation is needed.

Hermes can apply that instruction with the `kanban_release` tool (`task_id`, optional matching `runs`, optional `board`) or from its native terminal:

```sh
hermes kanban release t_0123456789abcdef --owner-message --json
```

The CLI needs the inherited live owning-chat bridge. Standalone shells, environment variables naming a session, delegated workers, and caller-supplied writer/message objects cannot supply that custody. The ordinary operator CLI without `--owner-message` remains a separate existing route.

The release remains an **agent** act. Its `stop_released` receipt includes the verified user-message action, current stop episode, owning session and amount. Exact duplicate delivery returns the existing receipt; one message cannot release a successor stop. A lost/changed turn lease, newer user input, wrong owner or different target/amount refuses release.

An instruction can release ordinary budget stops, administrative scope stops (`run_budget`, `owner_instruction`, `same_error_three_times`), and an exhausted reviewer allowance. The existing canonical `renew_scope` operation retires the private reviewer allowance without deleting its debit history. Unknown scope-stop formats, provider/safety restrictions, containment, human-action asks and credential/physical-action requirements stay held. Other explicit user/unknown-origin budget caps are preserved; a conflicting reached cache-read cap reports `budget_limit_in_force`, not spending permission.

Existing read-first protection still applies. If a refusal prints comments or budget events, Hermes can acknowledge exactly the newest printed item with tool argument `seen` or CLI `--seen ID`. This acknowledges text already shown to that same agent session; it is not a user confirmation or a new authorization.

Release never completes work or satisfies parents. Open parents leave the card waiting in `todo`. An `ok` receipt reports `execution_started: false`: verify a later admitted run separately rather than treating `ready` as proof of execution.

Tests: `test_kanban_owner_instruction.py` covers real tool and CLI/socket custody, refusal reasons, dependencies, replay and eligibility races. `test_kanban_real_board_owner_instruction.py`, opted in with `HERMES_TEST_BOARD_SOURCE`, runs each entry against the real disposable Board after ten actual fixture reviewer leases, checks allowance retirement and duplicate receipts, then obtains another canonical lease. These fixtures are not production live evidence.
