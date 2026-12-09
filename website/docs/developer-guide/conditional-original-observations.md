# Conditional original observations

Required invariant: every original-record, hydrated-record and physical-runtime
latest read obtains a fresh authenticated CP observation. No retained value may
be returned after an ownership, readiness, malformed-response or transport error.
A validator is not CAS/admission authority; existing write fences remain unchanged.

CP expansion: softmax-universe/daveey-hermes-control-plane#576 must be merged and
live before this client migration. It was deployed at `415b76186845494a03473ba3765151e78c7fbd86`.
Existing routes/shapes remain supported; this is not a contract-tightening release.

Suggested mechanism implemented: `AuroraTransport` negotiates the additive
`/conditional/read` route for the three exact physical observation paths only.
Every call reaches CP. The successful opaque token binds the complete request to
CP's transactional raw-DML content clock (or the complete latest tuple). Unknown
or evicted server validators cause full misses. Only a definitive HTTP404 from
that additive route negotiates the original read; auth, busy, corruption and
network errors never select an older cached value or another read route.

The existing explicit `storage_unavailable` to paged-record expansion remains
separate and unchanged. Catalog and title-catalog routes are not migrated.
Mutation routes are never memoized or replayed.

Each transport owns a thread-safe LRU bounded to128values and16MiB of retained
JSON plus request keys. Values are immutable serialized JSON and are decoded into
fresh detached objects for every caller. Requests include endpoint, physical
owner, session, legacy option, query/header context and underlying client identity.
Transport closure clears retained values; an oversized value is returned but not
retained. There is no TTL or stale-on-error path. Out-of-order concurrent responses
can reduce hit rate but cannot grant an unvalidated value on a later request.

This reduces array transfer/materialization on unchanged owner reads, not every
client-side row conversion. Server/client fixture timings are not Aurora capacity
or full-fleet rollout evidence. Incremental transcript append and ephemeral scope
retention are separate work within the owning card.
