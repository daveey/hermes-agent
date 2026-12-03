# Mac worker delegated gateway custody (v1 consumer)

This source-only consumer is a prerequisite, not native all-descendant acceptance or
permission to activate worker handoff. The worker daemon owns the provider and its
admission freeze, peer PID/start/coalition verification, fsync ledger and handoff
proof. The provider must freeze admission and verify that the requesting OS peer's
coalition belongs to the run before granting enrollment. CP79 is unchanged.
Daemon PR36 remains DRAFT/native-blocked until the composed native gate passes.
No gateway services (`ai.hermes.gateway`) are installed, modified or removed here.

## Run capability, not user configuration

The worker launch environment carries all three keys:

- `HERMES_WORKER_CUSTODY_SOCKET`: absolute AF_UNIX socket path
- `HERMES_WORKER_CUSTODY_RUN`: nonempty run ID
- `HERMES_WORKER_CUSTODY_TOKEN`: opaque provider capability (never logged)

These are ephemeral launch custody, not `.env` settings. If any is present, all
three must be nonempty. `HERMES_KANBAN_RUN_ID`, `HERMES_WORKER_RUN_ID`, or the
current Aurora daemon's `HERMES_CONTROL_PLANE_RUN_ID` without that complete
contract refuses Mac delegated launch, including empty markers.
The original launching run's values survive profile environment rebuilding and
supervisor stripping into both the restart watcher and gateway payload. A target
profile cannot supply or replace them. All keys and worker markers absent retain
ordinary startup's existing launchd/direct-child behavior.

## One connection per request

Stdlib-only AF_UNIX SOCK_STREAM, UTF-8 newline-delimited JSON, at most 65536 bytes
including the newline, one request per connection. Each exchange has an absolute
monotonic deadline of at most five seconds, shortened to the caller's remaining
deadline where supplied. No third-party dependency or daemon import is required.

Enrollment request:

```json
{"version":1,"op":"enroll","run_id":"...","token":"...",
 "target":"gui/<uid>/com.nousresearch.hermes.worker-runtime.<32lowerhex>",
 "nonce":"<32lowerhex>"}
```

Positive enrollment reply (after the provider has written AND fsynced its record):

```json
{"version":1,"ok":true,"enrollment":"<32lowerhex>","sequence":1,
 "target":"<exact request target>","nonce":"<exact request nonce>"}
```

Sequence is a strictly positive JSON integer (not a boolean or float). The consumer
validates the version, positive boolean, lowercase hex identity, exact target and
nonce. Refusal, timeout, malformed/incomplete/oversized JSON, duplicate keys and
identity mismatch are custody refusals. Provider error text is not echoed.

Only after successful enrollment does core bootstrap its unique owned target.
Immediately after successful bootstrap it disables only that target's future
relaunch (not the running job), then opens a new connection to bind:

```json
{"version":1,"op":"bind","run_id":"...","token":"...",
 "enrollment":"<enroll reply>","sequence":1,
 "target":"<same exact target>","nonce":"<same enrollment nonce>"}
```

The bind positive reply has the same shape as the positive enrollment reply and
must match enrollment, sequence, target and nonce exactly. The provider probes the
exact target and binds native identity/coalition. Inaccessible or early exit is
unknown, not evidence of absence.

## Sticky uncertainty and fallback boundary

`CustodyRefusal` never becomes `None`: initial runtime startup reports
`RuntimeStartError(reason="worker_custody_refused")`; the detached restart watcher
fails without direct-Popen fallback, even if its stdio log cannot be opened.
Bootstrap/disable refusal or timeout also refuses without retrying submission.
There is no cancellation or automatic unenrollment, including timeout and absent
labels while an enrolled submitter may still submit. Each new label/replacement
needs a new enrollment. Errors after enrollment retain the provider's uncertainty.

Worker launches skip the global finished-job scan entirely. The dedicated
`com.nousresearch.hermes.worker-runtime.` namespace is disjoint from legacy
`com.nousresearch.hermes.runtime.` cleanup. Core never removes worker targets on
completion: the loaded, disabled job retains the coalition reference needed by
the provider. Removing a temporary plist containing the launch environment is not
unenrollment and does not unload a job. Enrollment failure issues zero launchctl
calls, including cleanup.

## Evidence boundary

`tests/hermes_cli/test_gateway_worker_custody.py` uses a real AF_UNIX fake provider
and mocked launchctl for portable framing, refusal, ordering and retention proofs.
`test_gateway_worker_custody_callers.py` executes the native dispatch branches with
mocked launchctl/Popen (no real gateway or launchd submission). Existing ordinary
startup tests remain controls. These are source/wire proofs only. The parent must
exercise the exact reviewed composed core/provider heads on signed macOS Python,
including actual gateway startup/restart and legacy custody, before full handoff
acceptance. Do not infer activation or merge authorization from these tests.
