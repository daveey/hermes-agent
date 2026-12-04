# Aurora origin owner publication

`hermes -p <profile> kanban origin-create --request-file - --json` and `origin-adopt` are trusted local courier adapters for a configured Aurora control plane. They do not open SQLite. Without Aurora configuration they refuse before local board initialization. Delegated-child Kanban mutation denial applies unchanged.

The courier input is the immutable authenticated hub envelope: tasks/create uses key `<profile>/<board>` and args `{origin,create}`; tasks/origin-adopt uses key `<profile>/<board>/<task_id>` and args `{origin}`. The origin is exactly `{gateway,profile,session}`; `from` must equal `gw:<origin.gateway>`, `to_gw` names the owner, and the key profile must equal the active profile. Unknown create options, unproven creator/self-work claims, malformed routes and absent credentials refuse. This is an OS-local trusted courier interface, not a public envelope-authentication endpoint.

Existing CP URL/bearer configuration is used. The profile-scoped secret `HERMES_CP_CARD_PUBLISHER_TOKEN` supplies the additional publication capability. The server must provision its SHA256 fingerprint to one exact gateway/profile/board route in `card_publication_publishers`; global CP bearer possession alone cannot authorize owner publication. Store this secret through the supported secret configuration flow, not in command-line arguments or ordinary config settings. No credential enrollment or hub activation happens automatically.

Create forwards supported fields to canonical POST /v1/cards with the producer's supplied idempotency key (or an immutable envelope-derived fallback) and explicit publication intent. It never synthesizes a binding from its request: the returned marker must appear in the server's persisted `origin_bindings`. Explicit `kanban-placement` in a same-owner local-origin intake is mapped to the actual origin session; cross-owner placement is refused. Other explicit session IDs are validated by the canonical CP writer. The configured BB intake's `tenant` is forwarded. Adoption uses the canonical card version and POST `/v1/cards/{id}/origin-bindings`; the server refuses legacy/unqualified ownership rather than relabeling a global card.

Owner response `origin_creation` carries `request_id`, the exact persisted `binding`, and deterministic `child_request_id`. Its `handoff_complete` is always false. Owner acceptance proves create/adopt only; it is NOT an origin receipt, retirement attestation, full hub handoff, or restored self-work protocol. Origin acceptance is a separate CP-authoritative step below. Exact request replay carries the original accepted creation identity and does not create another task.

The whitelist source for hub publication is GET /v1/cards?publication=true&gateway=...&profile=...&board=... . It is one complete repeatable-read snapshot, not independent offset pages. Callers must inspect `complete`, `state`, `has_more`, and `reasons`; legacy aliases remain UNKNOWN even with a complete qualified scope. The full server contract and authority/privacy/retention behavior are in the CP repository's docs/qualified-card-publication.md.

## Origin acceptance receiver

`hermes -p default kanban origin-bind --request-file - --json` is the thin origin-side receiver. It forwards the **exact** server-stamped `sessions/origin-bind` envelope as `{"request": envelope}` to `POST /v1/origins/accept`, using the existing CP client and the profile-scoped `HERMES_CP_CARD_PUBLISHER_TOKEN`. CP must authenticate that credential against the **origin** gateway/profile route, not the card owner's publication route. A global CP bearer is insufficient. No local session/board database is opened, and no local receipt is synthesized.

The receiver rejects delegated child contexts, absent credentials, malformed bindings and mismatched origin profile, gateway, session key, owner sender or task record key before HTTP. Only an authoritative accepted receipt matching request ID, binding ID, owner, origin, canonical SHA256 binding hash, integer publication version at least the requested version, and nonempty resolved session is returned, unchanged (including server extensions). This version rule matches the hub's receipt verifier. CP owns durable replay and conflict enforcement. Legacy reconcile actions are not implicitly promoted to origin acceptance.

Uncertain transport or unverifiable responses return sanitized pending JSON and nonzero exit. CP authentication/other 4xx refusals return sanitized rejected JSON and nonzero exit; no raw CP exception text, envelope or secret is printed. The hub currently treats nonzero adapter exits as pending, so a credential refusal remains visibly unaccepted and needs operator repair.

## Producer option fidelity and idempotency

Create forwards `tenant`, `idempotency_key`, `priority`, `goal_mode`, `goal_max_turns`, `max_runtime_seconds`, `max_retries`, `skills`, `requires`, `runs_on`, `initial_status`, and `human_request` without rewriting them. Other existing supported fields remain supported and unknown fields fail closed. Omitted `initial_status` preserves CP's existing `ready` default; `session_id` becomes `owning_session_id`, and only an explicitly same-owner origin can resolve `kanban-placement`.

A supplied producer idempotency key is preserved exactly; only omission generates the courier's `origin:<envelope digest>` fallback. For supplied producer keys, core sends a top-level `courier_request_hash` alongside the create payload, separate from the frozen publication schema. For fallback keys the immutable hash is already in the key, so no redundant hash field is added. CP includes that hash in immutable replay comparison, so envelope-only changes conflict even with a supplied producer key. New CP create fields omitted by older producers are excluded from the legacy payload hash, preserving their exact replay identity across upgrades. Goal options are persisted in card metadata (`goal_mode`, `goal_max_turns`), and explicit placement constraints in `metadata.kanban_requirements` (`requires`, `runs_on`); retry/runtime/skills/tenant/priority/idempotency remain canonical card columns. Blocked intake retains its structured human request and uses CP's existing typed hold/ask creation.

For historical full-claim creates (whose old fallback key included mutable claim
fields), a 409 without a supplied producer key invokes CP's supported
`POST /v1/cards/origin-replay` with the exact request. CP must verify the historical
full-claim hash preimage AND its existing accepted publication payload hash before
persisting a private immutable replay alias. It never rewrites the old key,
binding, obligations or accepted input hash. Once verified, saved-envelope and
changed-claim retries preserve the same card. Missing historical evidence stays
pending/nonzero; known recovered immutable-identity changes conflict. Do not guess
claim history or infer legacy adoption. This recovers owner-create only, never an
origin receipt; full semantics are CP `docs/origin-acceptance.md`.

Tests: `scripts/run_tests.sh tests/hermes_cli/test_aurora_origin_owner.py tests/hermes_cli/test_aurora_origin_receiver.py tests/test_aurora_kanban.py`. The CP suite additionally supports explicit current-core integration via HERMES_ORIGIN_CORE_ROOT and HERMES_ORIGIN_CORE_PYTHON: it executes this checkout's real configured CLI against loopback HTTP and PostgreSQL, proving accepted create/replay/adopt and exact qualified marker readback, with isolated homes and no SQLite fallback. A frozen historical protocol fixture is not evidence for this producer.
