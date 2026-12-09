# Shared JSON-decision evaluation harness

Run from the core checkout with Python 3.11+; only stdlib and the stdlib-only
`hermes_constants` home resolver are needed. There is no agent/tool execution,
provider discovery, paid fallback, automatic retry, or dataset-supplied code.
A scenario asks for a JSON decision; the harness does not act on that decision.

## Dataset contract and resolution

Every nonblank JSONL line must have exactly these fields:

```json
{"id":"example-1","prompt":"Scenario ... Return JSON with action and owner.","role":"planner","category":"ownership","source":"curated-example","expected":{"action":"defer","owner":null}}
```

This example is illustrative, not a model result. IDs must be unique; all fields
except `expected` must be nonempty strings. `expected` is a nonempty object.
Duplicate JSON keys, NaN/Infinity, malformed rows and empty datasets are rejected
before any model calls. `role`, `category`, and `source` are evaluation metadata;
they do not create privileged system messages. Prompts are sent as user input.

`--dataset` accepts an explicit file path or a simple name such as `kanban-v1`.
Names resolve in this order:

1. `<get_hermes_home()>/evals/datasets/<name>.jsonl` (installed state payload).
2. `<get_hermes_home()>/repos/hermes-state/home/evals/datasets/<name>.jsonl`
   (a local state checkout).

`--dataset-dir /path/to/datasets` replaces that entire search list, not merely
its first entry. Explicit paths are used literally; missing paths do not fall
back to another file. Private scenario data need not be committed to core.

## Pool invocation

Set an **explicit subscription pool URL and token**. The harness cannot determine
whether an arbitrary endpoint bills per-token; the operator must select the
subscription endpoint. It never reads Hermes provider credentials or defaults
to api.openai.com. No fallback route exists.

```bash
export OPENAI_BASE_URL='https://YOUR-POOL/v1'
export OPENAI_API_KEY='YOUR-POOL-TOKEN'
export OPENAI_MODEL='YOUR-POOL-MODEL'
python -m evals._harness --dataset kanban-v1 --arms a,b \
  --dataset-dir /path/to/private/datasets --output-dir /path/to/new-run
```

CLI `--openai-base-url` and `--model` override the corresponding environment
values; `--openai-api-key` exists, but the environment avoids shell-history token
exposure. The URL may already end in `/responses`; otherwise `/responses` is
appended (include `/v1` yourself if required). The single HTTP POST uses Bearer
auth, `model`, `instructions`, user `input`, `store:false`, and `stream:false`.
The endpoint must support non-streaming OpenAI Responses JSON. Redirects are
refused, TLS validation is retained, and HTTP errors never cause route fallback.
`--timeout` sets the HTTP socket timeout, not a hard total streaming deadline.

### Arms

Without an arm config, all selected arms share `--model`/`OPENAI_MODEL` and the
same generic JSON-only system prompt. They are explicitly labeled
**`smoke-identical-settings`**, not causal A/B evidence. No default model is
silently selected. To vary settings, pass `--arm-config arms.json`:

```json
{
  "a": {"model": "YOUR-POOL-MODEL", "system_prompt": "Return a JSON action decision."},
  "b": {"model": "YOUR-POOL-MODEL", "system_prompt": "Check ownership first. Return a JSON action decision."}
}
```

Each selected arm must be present. Only `model` and `system_prompt` are accepted;
missing settings inherit CLI model and the built-in system prompt. These runs
are labeled `configured-comparison`; they still make no causal claim. Scheduling
is deterministic (rep, case, arm), not randomized. `--reps` defaults to 1.

## Scoring and artifacts

The entire response must parse as one JSON object (no markdown fences). Every
top-level field in `expected` must exist and match exactly. Extra top-level
output fields are allowed. Nested objects/lists must match in full, including
array order; missing vs null and booleans vs numbers are distinct. No fuzzy
matching, model judge, substring decision scoring, or shell hooks are used.

The output directory must not already exist (prevents accidental mixing):

- `manifest.json`: dataset path/SHA-256, full model/system settings and endpoint
  (never the token), repetitions and comparison label.
- `cases.jsonl`: one record per attempted case/arm/rep, `pass`/`fail`/`error`, raw
  output, expected and parsed values, response ID, usage if supplied, wall time,
  and metadata. Transport/protocol errors remain **error rows**, never exclusions.
- `summary.json`: planned cells, total/pass/fail/error counts overall and per arm,
  plus the manifest. Errors remain in the total denominator.

Protect these files as private data: they contain scenario identifiers, expected
values, model output, and system prompts. Exit status is 0 for all pass, 1 for
model failures, and 2 for configuration/CLI or infrastructure errors. If a run is
interrupted, its flushed JSONL remains; only completed runs have a summary.

For offline tests, inject a callable into `ResponsesAdapter(settings, call=...)`
or `cli.main(argv, call=...)`. The callable receives `(url, payload, headers,
timeout)` and returns a Responses JSON envelope. Such test fixtures are not real
model results. See `tests/evals/test_dataset_harness.py`,
`tests/evals/test_toolperf_dataset.py` and `tests/evals/test_goal_agreement.py`.

## Goal-judge agreement

`python -m evals._harness.agreement --fixture /path/to/labels.jsonl --model POOL_MODEL --output report.json`
uses the real `hermes_cli.goals.judge_goal` prompt selection, truncation and parser,
replacing only its model transport with the explicit Responses pool. It does not
qualify production auxiliary routing. Each row needs `id`, `goal`, `response`,
`source`, boolean `label` (done/not-done), and
`label_source: {"kind":"human","reference":"actual annotation record"}`.
The command cannot authenticate a claimed human author: operators must retain the
actual annotation record and must not relabel machine-generated answers as human.

Null labels refuse before inference. `--allow-pending` records predictions for
annotation, but pending rows never count as human agreement and prevent a passing
exit. Reports include false-DONE, parse/transport failures and agreement over all
human-labelled rows, including errors. Default minimum agreement is 0.8. A fixture
without human labels reports null agreement, never a fabricated score.
