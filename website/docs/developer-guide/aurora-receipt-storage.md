# Aurora receipt storage references

## Required invariants

The physical-owner Aurora assembly writes frozen config references, not another
copy of the frozen config per local-policy receipt. SQLite and explicitly
injected legacy graph adapters retain their original representation.

Before publishing a reference, Core PUTs the exact `policy.config_json` string to
`/v1/coordination/config-snapshots/{config_hash}`. The hash is SHA-256 over
canonical JSON encoding of that STRING (UTF-8, sorted keys, compact separators,
unescaped Unicode, finite numbers), not over its parsed contents. CP's verified
PUT acknowledgement must match the hash and byte size. Unknown publication
outcomes propagate without automatically repeating a session/admission write.

The new receipt stores `policy.config_json = {"v":1,"config_hash":"..."}`.
Core expands this explicit versioned envelope before reducers and public binding
reads. Old inline-string receipts and CP-expanded Track 2A receipts continue to
work. Unversioned pointer-looking legacy objects are not reinterpreted. Frozen
string bytes, route/lineage/identity fields, CAS revisions and original-cut tokens
remain intact. Original-cell adoption preserves its saved inline-or-reference
policy representation (the CP proposal allows only lineage/target changes),
while expected-binding comparisons use a separately hydrated policy view.
The immutable-object cache is handle-local, thread-safe and bounded to 32 MiB;
it holds verified bytes, never mutable caller dictionaries.

Admission results above 128 KiB are stored losslessly as bounded immutable string
chunks plus a small versioned manifest (hashes, exact expanded byte size and whole
result checksum). This applies to new runtime admission settlements, captured
unknown-result resolution and changed raw `gateway.admission.result.v1.*` rows.
Public `settled_result` expands the original result, including compressed history,
chaining input and accounting; no truncation or replacement with a later mutable
transcript is permitted. A result exceeding 64 MiB is refused BEFORE publishing
any object or settlement. Existing graph-delta limits remain in force. Missing,
corrupt, oversized or wrongly typed references refuse rather than returning an
empty result or authorizing re-execution. Snapshot objects are not TTL-deleted.

## Evidence-backed retirement

The existing epoch-fenced boot handoff-heal write also considers local policy
receipts with permanent, own-profile `gateway.retired_session.v1.*` deletion
fences for EVERY member of their complete current lineage. A missing row, old
receipt, ended timestamp, expiry marker, foreign/unscoped fence, archive hook or
partial lineage never proves deletion. Any retained target, peer, route or lease
contradiction vetoes retirement. Nonterminal workers veto it too. Opaque
subagent/delegation custody conservatively defers the pass instead of guessing
that its successor/checkpoint references are safe.

The transition moves only the live policy receipt into the
`gateway.local_policy.retired.v1:<id>` audit namespace, storing its frozen config
by the same immutable reference. Permanent replay fences and all admission
identity/result receipts remain; sessions, messages and canonical history are
not deleted. A differing prior audit record vetoes retirement. Epoch and graph
revision CAS cover evidence and transition together; a proven conflict rereads
all evidence, while a lost ACK is never replayed. Archival stays resumable and is
not treated as deletion. This is deliberately not a replacement for CP's generic
session deletion or a general orphan/TTL collector: where no permanent deletion
fence exists, the receipt remains.

## Suggested rollout mechanism

Deploy Track 2A's additive snapshot API/migration before switching Core writers.
The Core fleet must understand the new versioned envelopes before sharing newly
written receipts; old readers cannot decode Core's new versioned references.
CP's Track 2A compactor still independently handles old inline receipts using its
own database provenance and expanded view. This switch does not invoke that
compactor, production maintenance or the existing TTL sweepers.

Rollback must first expand versioned Core policy/result/audit references through
an updated reader, then persist inline values under the existing owner/CAS guards.
Keep immutable snapshots throughout rollback and uncertain writes; there is no
snapshot delete API or garbage collection in this change. A successful code merge
is not evidence that a production scope has been compacted or retired.
