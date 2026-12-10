# Standalone stdlib batch runner

`python3 agent/stdlib_runner.py --session-dir /work/session` runs a small,
loop supporting OpenAI Chat Completions, OpenAI Responses and Anthropic Messages
using Python 3.10+ standard library only.
It does not import Hermes or require installation, a virtualenv, gateway, MCP,
Aurora, or plugins. Normal interactive and hub sessions still use `run_agent.py`.

This is a POSIX bare-container entry point, not a security sandbox. The model
can execute arbitrary bash with the runner's permissions, environment and network
access. Use a disposable container with appropriate external isolation. Bash must
be installed. Do not run it against untrusted inputs on your host.

## Session inputs

Create a fresh directory containing:

- `prompt.md`: immutable system prompt.
- `task.md`: initial user request.
- `config.json`: configuration below. Unknown keys are rejected.

```json
{
  "base_url": "http://127.0.0.1:8000/v1",
  "model": "your-model",
  "api_key_env": "OPENAI_API_KEY",
  "api_mode": "chat_completions",
  "max_output_tokens": 4096,
  "max_turns": 50,
  "max_cost_usd": 10.0,
  "bash_timeout_seconds": 60.0,
  "request_timeout_seconds": 120.0,
  "tool_output_max_chars": 20000,
  "input_cost_per_million": 0.0,
  "output_cost_per_million": 0.0
}
```

Only `base_url` (the API root, excluding the endpoint suffix) and `model` are
required. All other values above are defaults. Select `api_mode`:

| Mode | Suffix appended to `base_url` | Authentication |
| --- | --- | --- |
| `chat_completions` (default) | `/chat/completions` | Bearer token |
| `responses` | `/responses` | Bearer token |
| `anthropic_messages` | `/messages` | `x-api-key`, `anthropic-version: 2023-06-01` |

For Anthropic, use `base_url: "https://api.anthropic.com/v1"` and
`api_key_env: "ANTHROPIC_API_KEY"`. `max_output_tokens` supplies Messages'
required `max_tokens` and Responses' `max_output_tokens`; Chat Completions
retains the endpoint's default. Responses uses stateless replay (`store: false`)
including returned reasoning/encrypted items; Messages preserves native content
blocks and batches parallel tool results into one user message.
Incomplete/failed Responses and truncated Messages fail rather than reporting a
partial answer as successful completion.

 Put credentials in the named
environment variable, never in config. Unauthenticated local providers can leave
it unset. No SDK, OAuth discovery, retries, streaming or provider fallback is used.
HTTP redirects are rejected (including same-origin redirects); configure the final
API root directly so provider credentials never follow a redirect.

Cost uses a compatible provider's `usage.cost` in USD when present; otherwise it
uses `usage.prompt_tokens` / `usage.completion_tokens` (Chat Completions) or
`usage.input_tokens` / `usage.output_tokens` (Responses and Messages) and the
configured per-million rates. Messages' cache-creation and cache-read input tokens
are included at the configured input rate; set a conservative rate for your cache
policy, since this minimal runner does not maintain a provider price catalog. Set rates when the provider does not supply cost: zero defaults mean
unpriced inference, so they cannot enforce a meaningful dollar limit. A request
may overshoot the budget by its own cost (unknown until completion); once reached,
no further request or bash call is started. Turn limits count provider requests.
A reply without tool calls completes normally, including an empty reply.
Numeric configuration, reported costs and token counts must be finite,
nonnegative and representable as Python floats (booleans are not numbers).
Invalid or overflowing cost arithmetic stops with a sanitized error; the meter
and stop event retain the last valid cumulative cost rather than infinity.

The only tool is `bash`, with a required string `command`, optional positive number
`timeout_s`, and optional string `description`. Unknown arguments are rejected.
`timeout_s` defaults to `bash_timeout_seconds` and is capped by that configuration
value; a model can shorten a deadline but cannot extend the session's ceiling.
`description` documents intent and is not executed. Commands run in the session
directory, without stdin or persistent shell state. All calls in a
response run serially. Each has a new process group; timeout kills the whole group
with SIGKILL. Remaining same-group background children are also killed when a
command finishes. A process that deliberately escapes its process group requires
external container supervision; this runner is not that boundary.

## Outputs and termination

- `log/journal.jsonl`: append-only start, assistant, tool, meter, error and stop
  events. Tool events include exit code, timeout status and spill path.
- `log/outputs/turn-NNNN-tool-NNNN.txt`: full raw combined stdout/stderr for every
  bash execution, including failures and timeouts. No output-size limit is applied
  to disk; size the container's filesystem quota appropriately.
- `log/turns.md` and stdout: one `meter turn=... cost_usd=... elapsed_seconds=...`
  line after each attempted provider turn.
- `log/result.md`: final model text, or last text plus a stop reason for limits or
  errors.

Tool responses contain a middle-truncated output preview of at most
`tool_output_max_chars` characters (including the truncation marker), exit code,
`timed_out`, `truncated` and `output_file`. Invalid UTF-8 is replaced in the
preview only; the spill retains original bytes. Preview memory is bounded
independently of spill size. The path is relative to the session directory.

Normal completion and limits exit zero; malformed inputs/provider failures exit
nonzero and produce a result and stop event when the log is writable. Provider
error text is not logged, to avoid copying credentials from URLs. Journals contain
model messages and tool output and must be treated as sensitive session data.
Reusing a session with an existing journal is refused rather than overwriting or
mixing runs. This runner does not resume sessions.

The AST import guard and loop integration tests are in
`tests/agent/test_stdlib_runner.py`. The subprocess tests run with `-I -S`,
removing site-packages and `PYTHONPATH`, against a local mock HTTP provider.
