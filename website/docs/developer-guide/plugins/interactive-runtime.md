# Interactive launch and tool control

Plugins may import exactly these helpers:

```python
from hermes_cli.plugin_runtime import (
    interactive_launch_env,
    interactive_launch_argv,
    poll_tool_control,
)
```

This is a narrow supported API, not permission to import `tools.context`,
`tools.interrupt`, `agent.delegation_context`, or the facade's implementation
imports. The [public API inventory](./public-api.md) and the real plugin private
import checker publish only these three named exports.

## Explicit human interactive launches

`interactive_launch_env(environ: Mapping[str, str]) -> dict[str, str]` returns a
copy. It removes Kanban pins/identity, Control Plane and Aurora CP credentials and
endpoints, worker custody, child-settlement, observer/watchdog capabilities, RPC
credentials, inherited invocation identifiers, cron/result state, and the reserved
`kanban` session source (with its explicit-source marker). Other session sources,
profile selection, HOME, PATH, virtual environments, locale and safety-policy
settings remain. It never mutates `os.environ`, reads a profile, or mints a fence.
Observer/watchdog helpers that intentionally need credentials must be launched
separately with their own narrowly scoped capabilities, not through the interactive
command's environment.

`interactive_launch_argv(argv: Sequence[str]) -> list[str]` wraps a nonempty argv
for destination-side cleanup. A persistent terminal server may have stale worker
or CP credentials that were never present on the sender. Merely cleaning the
sender's environment cannot remove those. The wrapper runs a stdlib-only Python
bootstrap at the destination, applies the same policy to its inherited environment,
and `exec`s the original argv without shell parsing. The destination requires
POSIX `env` and `python3` on PATH; Python isolated mode prevents environment-based
Python startup injection. Pass the list as argv. For a shell-only transport use
that transport's established argv quoting; never concatenate unquoted arguments.
The helper itself performs no execution, network or filesystem operations.

These helpers are for an explicit human interactive launch after the launcher's
normal authority, runtime, placement, approval and spend gates. They are not
credential confinement, a sandbox or an authorization grant. They do not remove
credentials from profile files, authorize hosted host execution, or replace
`agent.delegation_context.scrub_kanban_env`: worker descendants must retain that
function's inherited board-write fence. Ordinary subprocesses must not use this
API to promote a descendant into an interactive operator.

## Synchronous invocation control

`poll_tool_control() -> Literal['continue', 'yield', 'stop']` accepts no arguments.
The real registry dispatch and authorized agent executor bind the invocation.

- `stop` persists until the existing owner clears it and always wins over yield.
  Polling stop does not consume a pending yield.
- `yield` consumes the existing coalesced request once, atomically across the
  current and acting-for thread aliases captured at invocation entry. Repeated
  requests are not a per-message queue. The tool decides how to hand off its work;
  this API does not kill processes or settle a card.
- `continue` means a qualified invocation currently has neither request.
- Unbound calls, expired copied contexts, changed profile/scope/session identity,
  and asyncio-task callers raise `RuntimeError`, rather than report a healthy
  false or consume another invocation's request. Do not silently fall back to
  private interrupt APIs after refusal.

The existing producers address synchronous tool-worker thread IDs. They cannot
identify which of two concurrent tasks on one event-loop thread owns a bit.
Therefore this API supports synchronous handlers, including the runtime's explicit
synchronous deadline handoff, but not asynchronous handlers or synchronous dispatch
called directly from an asyncio task. Offload the entire synchronous dispatch
through the runtime's context propagation boundary; do not offload only the poll.
A dispatch created on an asyncio task remains refused in a copied deadline thread.
There is no second task-local signal authority.

Generic `copy_context().run`, `asyncio.to_thread` and executor copies do not grant
control on a new thread, even when they copied a synchronous dispatch. Only the
runtime deadline boundary can transfer an existing synchronous execution binding
to its exact destination Thread object. Offloading a borrowed poll, including
offloading it and then starting a deadline, raises `RuntimeError` without consuming
the owner's signals. This restriction does not prevent normal profile/session
context propagation or a fresh synchronous dispatch with no inherited invocation.

Deadline work borrows a revocable invocation lifetime. A copied context stops
working after the owning dispatch exits, even on a reused pool thread. Physical
bits on an unrelated recycled deadline thread are not its authority. The captured
profile, hosted scope and session must still match at poll time. Existing hosted
tool allowlists and command authorization remain in force before dispatch.
