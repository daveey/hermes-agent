# Canonical call trace store

`agent.calltrace` is a pure-standard-library, local-only content-addressed store.
It is not a model tool. Its files must never be included in prompts or tool descriptions.
Enable with `hermes config set agent.calltrace true`, then start a new agent.
The default `null` enables tracing for dispatcher-owned autonomous worker runs only;
an explicit `true` or `false` overrides that automatic choice. `HERMES_CALLTRACE=0|1`
overrides the setting for a standalone process (other values are ignored). A
multiplexing gateway or a task scoped to a foreign profile ignores process-wide overrides
and worker identity, using only
the owning profile's explicit setting, so a launch profile cannot enable raw tracing
for a routed sibling. Delegated and non-dispatcher contexts do not inherit worker
auto-enablement. The AIAgent request phase binds an observer scope after request middleware
and Codex preflight. Provider sends within that scope record each attempt, including
429/5xx retries, stream reconnects and stream-to-nonstream fallbacks, and its success
or failure. OpenAI/Anthropic/Bedrock SDK automatic retries are already disabled.
Streaming outputs preserve raw JSON events (or the Responses terminal output), with
usage as reported, without consuming additional events. A nonterminal stream close
is a failed attempt, never a synthetic successful response. Committed proactive
prunes record the before/after item hashes. Auxiliary calls outside the scope are not
part of this main-agent trace. Provider-owned subprocess internals and HTTP encoding
negotiation that resends a rejected body without inference are not model attempts.

The owning profile home and working directory are bound at construction; files open
lazily under the session turn lease at `<profile home>/trace/<session id>`, outside
the project and session directories. Resumed agents append to the same store. A
trace initialization, serialization or write failure logs only its exception class,
disables tracing for that agent and never changes the model call's result or error.
Trace payloads are complete, unlike capped/redacted plugin hook payloads; the only
excluded request fields are local `timeout`, `http_client`, HTTP header/query options,
private Bedrock routing fields and the MoA handshake. OpenAI `extra_body` is merged
like the SDK's JSON body. Keep traces private, and disable with
`hermes config set agent.calltrace false`.

Bedrock binary image and sealed-reasoning carriers are copied into the trace as
base64 JSON strings, matching boto3's wire representation. Original bytes and
stream events passed to the provider/consumer are not modified. ConverseStream
usage is retained from the trailing `metadata.usage` event, including cache counts.

## Internal core API

`Trace` and `trace_dir` below are the internal `agent.calltrace.Trace` and
`agent.calltrace.trace_dir` names, bound by the core integration caller. This is
not a published plugin API: plugins must not import this module.

```python
# Bind the owning profile home at the call site, not from an ambient default profile.
path = trace_dir(profile_home / "sessions" / session_id, home=profile_home,
                 working_dir=agent_working_directory)
trace = Trace(path)
n = trace.record_request(provider_payload, turn=turn_id)
trace.record_response(n, ok=True, status=200, latency_s=elapsed,
                      output=json_output_items, usage=json_usage)
# On a failed attempt, use the SAME n and ok=False, status/error as available.
trace.record_edit(before_messages, after_messages, turn=turn_id, when="post_tool")
assert trace.rebuild(n) == provider_payload
```

Inputs are JSON values, not provider SDK objects. `messages` or `input` must be a list.
If both fields exist, `messages` is delta-encoded and `input` is retained in the frame.
Request numbers start at 1 and continue across reopened sessions. A response shares
its request's number; edits do not consume request numbers. The return value of
`record_edit` is false for unchanged content, including cache-marker-only changes.

The caller's session turn lease must exclude other processes writing the same trace.
Methods on a single instance are thread-serialized. Trace failures propagate so the
integration can log and disable tracing without aborting a live agent turn. After an
I/O failure the writer refuses further appends; reopen to repair a partial final line.
Do not immediately retry the same live writer after a disk failure.

## Format and verification

`blobs.jsonl` contains `{h, v}` for each unique canonical JSON value. Canonical JSON
uses sorted keys, compact separators, unescaped UTF-8 and rejects NaN/infinity.
`requests.jsonl` contains request, response and context-edit records. Request `frame`
is the hash of all non-delta fields, `key` selects the item list, `keep` retains a
prefix of the preceding request's items (zero when the key changes), and `add` is
the remaining item hashes. Edits preserve order in `after` and multiplicity in
`removed`/`added`; they never change the preceding-request delta base.

Ephemeral `cache_control` dictionaries are removed before hashing, including markers
in system/tool fields. `cache_points` stores integer dictionary ordinals in a
sorted-key preorder walk of the stripped whole payload. Lists retain their original
order. The walk excludes removed control subtrees. Default controls are restored as
`{"type":"ephemeral"}`; the optional parallel `cache_values` field preserves non-default
controls such as `ttl`, without putting volatile cache metadata into blobs. Other
cache-control types are ordinary content and are not stripped.

`rebuild(n)` restores the exact JSON payload and verifies its canonical SHA-256 and
UTF-8 byte count. It does not promise the SDK's HTTP whitespace or key ordering.
Opening an existing store validates blob hashes and replays/verifies requests,
responses and edits. It refuses unknown record kinds, malformed outcome/edit fields,
responses without a preceding request, and missing blob references in every record
kind before allowing resumed appends. Missing blobs or complete corrupt records
raise rather than silently restarting.
Only an unterminated last JSONL line is treated as an interrupted append and truncated.
Blobs are flushed before the referring request is written. Unreferenced blobs left by
an interrupted request are harmless and are reused on resume.

`trace_dir` returns `<profile home>/trace/<session name>`, resolving symlinks and
refusing a location inside the session or working directory. Nonstandard session
layouts require explicit `home`. It does not create directories. A new store creates
its directory with mode 0700 and new files with mode 0600 on POSIX. Traces contain raw
provider payloads, potentially including sensitive data; keep them private. Out-of-band
placement prevents accidental project-context discovery, not intentional file access.
