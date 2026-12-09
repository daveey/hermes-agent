# CP-only caller preparation and installed-home owner binding

The complete final caller release remains gated on every public repository and
physical cross-domain boundary. Aurora PRIMARY has NOT been switched by this
preparation series. Existing runtime SQL evaluation, including :memory:, is NOT
the selected final implementation: production coordination must use pure typed
row reducers and authenticated scoped CP cuts, with no local fallback.

The public Aurora constructor now binds Context to the existing physical install
identity and canonical target profile_home when that home's install root carries
an install_id. Provider selection remains the exact-home selector from #5305;
this does not switch PRIMARY or an unconfigured sibling. The root is resolved
from the target scope, not the launch profile. Missing install identities retain
the disposable/legacy constructor contract; existing malformed, dangling or
unreadable identities refuse without minting or downgrading.

Installed-home begin_epoch/current_epoch therefore use the typed physical runtime
allocate/observation routes, not profile-only /v1/runtime/epochs. The CP's remote
legacy-epoch refusal is unchanged. The owner also selects existing owner-aware
repository branches; this narrow constructor fix does not qualify every public
repository as SQL-free or reopen the B3 historical/soak work. This is selection
before I/O, never fallback after physical CP failure: owned refusals and unknown
outcomes propagate. Public and installed-style disposable-home runtime tests veto
both SQLite connection entry points, including memory, and exercise real HTTP
plus a dead-CP refusal without a local database.

## Physical lineage predicates

CPBindings with its real Context now implements lineage_owner, conversation_ids
and binding_marks through one runtime/sessions/lineage/read observation. Its
physical owner is the existing install_id plus canonical profile_home; profile
labels are not ownership. Requires CP's b3-binding-lineage.md route before final
activation (and existing physical provenance/raw BYTEA receipt migrations).
No migration or deployment is performed by this core change.

The original physical sessions.chat_id, not binding_targets.owner_id or scanning
other receipts, names the candidate owner. Its raw policy receipt must contain
the segment in a list lineage. Python json.loads semantics are preserved here,
including last duplicate labels, nullable/malformed receipts, string-only
conversation IDs, insertion order and first-occurrence deduplication. This is not
the JSON1 boot predicate, which intentionally uses first duplicate labels.

binding_marks preserves literal policy/legacy key presence, including SQL NULL
values. With no lineage_of it reads no session; when neither mark exists it
resolves no optional owner. The CP observation gates that lookup in the same
statement, so an unused foreign session does not change the marks result. When
the original predicate actually needs the session, foreign or unowned rows refuse
instead of becoming absence. An absent physical session cannot acquire an owner
from an unrelated receipt or stale binding-target projection.

Closed handles refuse before HTTP. Read-only handles work. CP errors, unknown
outcomes and malformed observations do not retry, initialize or fall back to
SQLite (persistent or memory). All four original readiness locks precede the
single MVCC snapshot; this read creates no epoch and changes no clock. The
snapshot confers no later restore/adoption/write authority.

Source mapping:
  sessions.id/chat_id -> CP sessions.id/metadata.chat_id, physically scoped.
  state_meta.key/value/rowid -> CP aurora_authority_receipts.key/value/row_order.
  coordination namespace=state_meta remains separate encoded metadata; it is not
  a replacement source for these original raw receipt predicates.

## Original receipt catalogs and peer ABA boundaries

With physical Context, receipt reads use only the original raw state_meta
receipt, never an encoded coordination namespace fallback. local_session_ids
preserves the original LIKE predicate (ASCII folding and the underscore's
single-character wildcard); list_lineages preserves the distinct binary GLOB
predicate. Both retain the binary key-index order observed from the actual
SQLite queries, not import row_order. NUL terminates predicate evaluation, not
the raw key suffix returned to the caller. Malformed receipts are skipped only
by the catalog contract, while exact receipt lookup refuses; literal NULL key
presence remains supported. Explicit graph-only injection retains its existing
legacy contract and is not selected after a physical CP error.

AuroraMessages.latest_conversation_boundary reads the original durable
(source, session_key) generation through authority/generations/read. It never
aggregates sessions or substitutes runtime_generation. Nonpositive original
values and empty peer components return None; absent/unprovisioned readiness
refuses. Signed int64 values and NUL-bearing UTF-8 keys are preserved. This needs
CP PR253 plus additive 059_coordination_conversation_generations.sql, reviewed
parent-owned original state.db conversation_generations backfill and its explicit
readiness before activation. The table shares the existing authority revision;
there is no fifth clock. Cross-domain boundary writers must join this authority
lock and the original session/ledger transaction; separate HTTP writes are not
an implementation. Session deletion must never delete this ABA history.

The physical lineage validator now reads original cells from the typed
runtime/sessions/original-cells/read cut, requiring CP's additive062 schema and
explicit raw-cell readiness. JSONB/projection is never used to fabricate them.
Complete original importer and writer qualification remains a release gate:
missing/corrupt/invalidated bytes refuse, with no local or memory fallback. The
preparatory schema's invalidation fence is NOT permission to activate before
those writers are complete.

Actual importer counterexamples (disposable fixtures, not production reads):
`migrate_sqlite._extract_session_metadata` maps both
`{"_branched_from":null,"_branched_from":"branch"}` and
`{"_branched_from":"branch"}` to the same marker projection, while original
SQLite JSON1 extracts NULL from the first and `branch` from the second. The
current importer does not retain the original model_config TEXT. Similarly,
`parse_timestamp` maps the distinct source doubles `0x1.954fc40000001p+30` and
`0x1.954fc40000002p+30` to the same microsecond datetime. Original compression
ordering can distinguish them. These are demonstrated information loss, not a
reason to normalize the original predicate or invent replacement clocks.

CP253 also qualifies long original generation keys: changing TEXT to BYTEA
alone does not avoid PostgreSQL B-tree tuple limits. Its physical row-order key
and exact BYTEA uniqueness constraint retain long source/session_key identity,
including NUL suffixes, while serialized on the original authority owner.
Parent insert-only replay must compare original key/content on conflicts; the
physical row-order conflict target is not permission to discard a different key.

## Original compression predicate and physical validator (not activated)

`original_compression.CompressionCut` now evaluates the actual original
compression-step and raw receipt lineage predicates without sqlite3. It consumes
only detached original session cells and original message epochs. Tests execute
`_CHAIN_STEP_SQL` and `validate_local_lineage` themselves as the disposable SQLite
oracles, rather than rewriting those oracles. In particular, continuation
selection uses strict JSON1 validity/first duplicate labels, while reset-edge
validation uses Python JSON parsing/last duplicate labels. Original epoch
precision, message windows, worker-parent isolation, priority and binary-ID
ordering are preserved. Reset edges must independently bind the child's physical
parent; relying on compression selection to check that condition masks a bug.

The physical CPBindings.validate_lineage operation now consumes the typed raw
original-cell cut, decodes its strict tagged scalars and runs CompressionCut
against its same-statement raw receipts. It makes one CP read, changes no clock,
and refuses unknown/dead CP, readiness or malformed inputs without replay or
fallback. Tests execute the actual public operation with sqlite3.connect vetoed,
including memory, against original SQLite differential oracles. It is also
exercised through actual TCP -> CP -> owned PostgreSQL with exact submicrosecond
epoch order and duplicate-label configuration. This is NOT PRIMARY constructor
activation: complete raw writers/readiness and compression adoption remain
unfinished, so the staged core must not be selected automatically yet.

## Remaining release gates

The physical config-state prerequisite CP274 is canonically merged (reviewed
ee5842e3a3d757e48f95d112d9abd389fbe185c2, landed
55803c86e02452f1cf63cf338704c9e10084b14f). This is source custody,
not deployment, domain provisioning or permission to activate PRIMARY.

The owner-bound public get_model_config_value now uses one original-cell cut,
never a JSONB projection GET. It preserves tolerant Python JSON parsing, last
duplicate labels, exact integers, null values, literal dotted keys and supplied
defaults. A valid cut without the session returns the default; a missing domain,
foreign owner or unavailable CP refuses instead. This does not qualify the
general SessionRecord/config catalogs, which still require their atomic reads.

Owner-bound sessions.owns_session/resolve_id/declared_scope_identity/
is_kanban_owned and lineage.chain/tip/is_fork_child/resume_lineage_ids also use
one original-cell read per public call. Physical install_id + profile_home is
ownership; profile labels, projected lineage and the profile cache are not.
Exact ID lookup precedes unambiguous escaped LIKE-prefix matching (ASCII-only
case folding and original embedded-NUL behavior). Fork identity uses Python's
last duplicate JSON label and parent-bound markers. Forward compression uses
the original JSON1 first-label selector, original exact epochs/message activity,
ID tie-breaker and 1000-step bound; display resume uses the original backward
compression-parent test, fork/reset/tool boundaries, cycle detection and 100-ID
bound. Kanban classification checks both source columns over that same backward
lineage. These are intentionally different predicates, not one projected path.
Valid absence retains each public operation's original result. Missing/unready,
foreign, malformed or unavailable CP refuses; reads do not replay or fall back.
Read-only handles are supported. No new CP migration or write API is needed:
these consume the existing bounded original-cell endpoint/readiness. The
owner-bound public conversation_root/tool_rotation_root/is_compression_child/
resolve_resume_target/delegated_child_lineage_ids now also consume one original
cut per call. Conversation-root traversal preserves the distinct 100-ID bound
and dangling-parent result. Tool rotation follows only tool-to-tool compression
parents with Python-last parent-bound fork/reset markers. Compression-child
classification uses the caller's supplied record and the cut's original parent,
not a replacement projected child GET. Delegated display lineage observes the
original tolerant Python config and backward lineage on that same cut.

Resume-target selection is NOT tip selection: after original compression-tip
resolution it walks at most 32 forward nodes, chooses the deepest physical node
with any message (including NULL/malformed timestamp cells), skips JSON1-first
branch/delegate/reset marker presence and tool children, and excludes only the
original exact-nonempty-peer legacy reset reasons. Sibling selection is original
started_at binary scalar order then binary ID; last_activity_at does not select
this walk. CP errors propagate without the legacy projected resolver's catch-and-
return fallback. Read-only calls remain fresh and write nothing.

Owner-bound lineage() now consumes CP's full original-record cut rather than a
projected lineage or a tip alias. CP prerequisite PR280 is canonically merged:
reviewed 629a07f244bd4e5c35bf54f0ec9a08bdc6dae324, landed
094b346cbf146e01d3c683ecf823cf59a9fec871. Its additive migration
sql/070_original_session_records.sql leaves original_session_records_ready false
for every owner until explicit preparation. The versioned session-record-v1
bytes live on the same original sessions row, not a second session ledger.
Each record retains source_row_order from the physical sessions rowid. The core
rechecks unique signed-int64 row orders and exact keys/scalars, sorts this order
before the stable started_at scalar sort, and retains the original oldest-child
selection on tied starts. Parent links, explicit fork markers (including JSON
last-key semantics), cycles and absent rows follow the original public contract.
No arbitrary 100-hop cap is inserted into this particular original traversal.

Owner-bound sessions.list_row() also reads this complete cut, but returns only
the original nine picker columns. It deliberately does not call get(), parse
model_config, resolve prompt/tool bodies, flush usage, normalize nullable cells,
or apply the rich SessionRecord's trusted-epoch degradation. This preserves the
existing compact public contract even for damaged, unrelated fields. Both
operations require one authenticated, physical-owner read; errors propagate with
no projected/local fallback or replay. Read-only handles remain fresh.

The owner-bound public sessions.get now consumes the typed CP prerequisite
/records/hydrated/read: full original session rows and the physical system_prompts
source table in ONE owner/readiness-fenced MVCC cut. Both system_prompt_hash and
tool_names join that same source. The rich original SessionRecord converter is
reused after exact COALESCE(body, inline) hydration; empty bodies are not absent,
nullable keys do not join and raw TEXT/BLOB/numeric storage classes stay distinct.
Literal config/origin/tool JSON TEXT and nullable fields are not reconstructed
from projected metadata. Missing prompt scope/readiness refuses even when the
physical session has no hash; a provisioned empty prompt scope proves absence.
The complete new public consumer file has 61 base failures (zero setup errors),
61 passes with runtime sqlite3.connect + dbapi2.connect veto including memory,
and assertion-killed selection/owner/coalesce/tool-join/duplicate/revision/replay
mutants. This read capability requires CP PR283 (additive migration072); it is
not a claim that that prerequisite is deployed or a parent import is ready.
Catalog/listing paths, all remaining writers and automatic PRIMARY construction
remain incomplete. General session writers must preserve this joined source
cut in their original atomic boundary before assembly.

The owner-bound public prompt_refresh_epoch/request_prompt_refresh now use the
original raw authority receipts in the existing four-clock graph transaction.
The original state_meta keys prompt_refresh.epoch and prompt_refresh.epoch:<id>
are distinct from encoded coordination metadata and session model_config.
Requests increment the maximum over the profile and ALL original session keys,
including missing sessions; reads take the maximum of the exact profile/session
keys. SQLite's original ASCII decimal-prefix signed-int64 CAST is reproduced in
pure Python, including NULL, saturation, malformed text, NUL and negative values.
No wall clock or new shadow clock is introduced. The counter remains literal
TEXT; insertion order and unrelated rows/domains are preserved. Only proven
revision_conflict retries; unknown committed HTTP outcomes are never replayed.
No new migration is required: original raw state_meta backfill and readiness of
the existing four owner domains are still parent-owned prerequisites.

Physical lineage validation and read-only compression_adoptable/restorable now
consume original cuts; atomic adoption writes and handoff-head resolution still
need their complete joined session/receipt boundaries. The existing public
sessions.end/update_cwd/publish_git_metadata calls now carry physical owner and
epoch to the qualified lifecycle endpoint, requiring the CP lifecycle writer
prerequisite before use. This is not ledger-gated end or automatic assembly.
Original configuration writers replace_session_config/patch_model_config/
update_model/set_runtime_lock/set_yolo now use the joined physical config-state
prerequisite when the context is owner-bound. Exact raw config TEXT, four-clock
CAS and session/event publication are one CP transaction; no detached read/modify/
write or unknown-outcome replay. The final original-cell config read assembly,
patch-at-tip and general session mutations remain unqualified.
Original runtime/general session mutations, policy refresh, ledger-gated ends
with conversation generation, transcript/result custody and hosted session joins
must close before automatic PRIMARY constructor assembly. No unsupported branch
may be silently retired. The existing session adapter remains required.

Final acceptance requires actual whole-consumer behavioral base/head and mutation
proofs, real public operations with sqlite3.connect vetoed including memory,
dead-CP/no-path-write proofs, full check/lint, exact CI, independent high-risk
exact-head review and canonical merge. A published preparation branch is not the
final core release and does not mean the store is migrated or deployed.

The parent owns online zero-gap INSERT ON CONFLICT DO NOTHING backfill with
conflict checks, mtime_ns/size data_fence quiet window, atomic activation,
postactivation catchup, 24h observation and quarantine. No gateway/always-on stop,
Desktop fence, production import or live SQLite test is authorized here.

## Original title-family catalogue consumers (still not automatic PRIMARY)

Required invariant: owner-bound public get_title/get_title_source/get_by_title/
resolve_by_title/next_title_in_lineage/title_holder preserve the original source
predicates in one CP cut, without a projection, local SQL evaluator or replay.
Scalar title/provenance reads use the existing full-record route and do not
hydrate unrelated prompt/config/counter cells. NULL title suppresses provenance;
empty title does not. Exact stored scalar values and physical owner are retained.

The four catalogue operations require CP283's owner-only
runtime/sessions/original-cells/records/hydrated/catalog/read route. It shares the
existing graph+prompt lock order, readiness, combined byte budget and single MVCC
statement, without inventing a target id. Core validates the complete bounded
full-record/prompt envelope and restores physical source_row_order before stable
sorts. Empty provisioned owners and read-only handles work; errors, unready or
foreign domains and unknown HTTP outcomes refuse without fallback or replay.

Exact title equality remains binary/full-length. Numbered matching reproduces
escaped SQLite LIKE with ASCII-only folding and NUL termination, not Python's
Unicode casefold or a numeric-suffix regex. Resolution prefers the latest raw
started_at storage-class ordering, not the largest suffix. Next-title numbering
uses the original separate Python regex after that SQL-like selection, preserving
Unicode digits, trailing-newline behavior, empty titles and unsanitized strings.
Title-holder exclusion preserves SQL NULL behavior and does not retire Bot Chat.

Bot Chat resolution never falls through to numbered siblings. Retirement uses
original holder archive flags and the preferred compression tip's reason from
that SAME snapshot, including original message activity. The existing pure
CompressionCut now accepts actual SQLite scalar classes in declared TEXT fields
(which can retain BLOBs), while still rejecting containers, booleans, NaN,
wrong keys and duplicate ids. No source value is fabricated into text.

get_by_title deliberately resolves only system_prompt; unlike get, its original
SQL does NOT join tool_names. The permanent whole-consumer oracle demonstrates
this asymmetric hash/pin behavior, raw prompt COALESCE, scalar getters, exact/
LIKE/NUL differences, suffix and epoch ordering, Bot Chat retirement and same-cut
message activity. Actual HTTP public operations veto both SQLite connection
entry points including memory. This closes six read consumers, not the rich
listing catalogue, general writers, ledger-gated ends or constructor release.

Source mapping remains original sessions full rows/source rowid, original
system_prompts rowid/hash/prompt, and original messages timestamp cells in the
same CP cut. Parent-owned online preparation must retain each source; these
readers neither import nor provision readiness. No new schema beyond CP283's
additive 072_original_prompt_cells.sql is introduced by these core consumers.

## Original atomic compression adoption (still not automatic PRIMARY)

Required invariant: public bindings.adopt_untracked_compression must compare the
expected binding and recheck the exact source cut before atomically publishing
receipt, route and logical runtime revision. A preview grants no later authority.

The physical Context now selects a pure Python reducer over the new CP original
adoption transition read/replace boundary. All original child/owner/route and
lineage predicates are evaluated on one full-record/message/receipt/routing cut.
The CP checks all four original clocks, original authority epoch and exact cut
SHA256 under existing metadata -> authority -> ledger -> workers locks before
ONE transaction publishes the raw receipt, raw route, runtime_revision and
source-derived full record. Only authority's existing clock increments; the other
three domains remain unchanged but participate in CAS. No fifth/shadow clock,
generic SQL ingress or SQL evaluator exists. Expected-binding mismatch and absent
adoptable children are true no-ops; even these require a current epoch.

Only proven 409 revision_conflict causes bounded reobservation/reduction. Lost or
invalid ACK, dead CP, owner/readiness/epoch refusal never replay or select SQLite.
Read-only and closed transaction handles refuse before HTTP. Whole public writer
tests run real loopback HTTP with both SQLite connection entry points vetoed,
including memory; the original SQLite adoption transaction is the independent
oracle in test-only saved connections. Actual PG tests prove cross-row rollback
on late SQL refusal and lock-wait revision recheck, not separate HTTP writes.

Prerequisite: reviewed CP original-adoption-transition routes and existing full
original-record readiness/schema through migration072; no new migration, automatic
readiness, import or activation. Importers must retain full original rows and
projected/original runtime_revision parity, literal receipt/route TEXT and source
order. General writers, listing and constructor closure are STILL incomplete.

## Physical catalogue aggregates (preparatory, not constructor release)

Required invariant: aggregate public readers use original cells from one physical
owner/readiness-fenced cut, not profile-label projections or stored counters as a
substitute for actual source message rows. Missing/unprovisioned domains, malformed
cuts and unknown transport outcomes must raise, including zero/negative-threshold
queries. Never retry a failed observation or open SQLite, including memory.

Physical Context now routes sessions.count_with_stored_prompt, count_at_least,
count_empty, is_empty_candidate, first_session_started_at, longest_session_id and
distinct_session_cwds, plus messages.count_all/has_any_message, through the existing
records/hydrated/catalog/read boundary. This is one authenticated POST, no write,
provisioning, cache, fallback or new schema. The existing original prompts domain
must be provisioned even if empty, as required by that read contract. Seven session
verbs and two message verbs are covered; list/count-with-filters, search, remaining
writers and automatic PRIMARY selection are NOT qualified by this change.

Prompt count uses IS NOT NULL on inline/hash cells, not resolved-body truthiness.
Empty-candidate classification uses NULL title and actual messages/children, not
message_count. Empty-history count additionally requires the source numeric zero
counter, ended_at IS NOT NULL and archived=0. Longest counts ALL physical message
rows (inactive/compacted included), preserving the original covering primary-key
index's binary-id tie order. First-start uses original scalar MIN ordering before
float conversion. CWD grouping retains original storage class/order and only ASCII
space TRIM, and MAX(COALESCE(ended_at,started_at,0)); archives are caller-selected.

The permanent whole-consumer file compares actual original public operations over
the real source schema with owned HTTP consumers and both runtime SQLite entry
points vetoed. Separate real CP TCP/PostgreSQL evidence exercises all nine verbs,
empty ready owners, read-only handles, exact physical owner payloads and each
missing graph/prompt/raw-record readiness domain. Test-only SQLite is an oracle,
not a runtime evaluator.

Remaining source-admission obligations are explicit: the existing CP session-key
contract accepts TEXT identities only; BLOB/NULL session keys must refuse, never
be coerced. The catalogue activity cut currently joins messages to owned sessions;
it cannot represent retained source orphan-message rows. The oracle includes an
orphan fixture to qualify the reducer, but that does NOT prove CP import/transport
coverage of orphan sources. Final source census/import conflict handling and any
required typed physical-source extension must resolve these cases before this
card's final constructor release. No source row may be silently omitted to make a
readiness bit true. This preparatory source is not a declaration that all B3 stores
are migrated, deployed or ready for activation.

## Physical filtered session totals

Owner-bound sessions.count_sessions and count_by_source now consume one original
hydrated catalogue cut, including raw authority receipts. They preserve the source
archive flags, include/exclude source SQL (including its local-created-source OR
arm), literal source groups and their order, escaped ASCII-folding CWD predicates,
JSON1-first child visibility, legacy branch/reset boundaries, and the complete
cycle-safe compression-lineage message floor over original stored counters. These
are not rich-record conversions or CP projected totals. Superseded reset segments
are excluded using the same-cut raw policy receipts and original end_reason cells;
the receipt's indexed JSON1-first predicate remains distinct from the later
Python-last lineage parse. An admitted malformed last-empty lineage refuses with
a typed storage error rather than returning a plausible total.

UTF-8 JSON BLOB configurations retain marker predicates even when an unrelated
JSON string contains invalid UTF-8. CWD LIKE uses the original SQLite UTF-8 reader's
continuation-run behavior, not Python replacement decoding; literal BLOB grouping
is not coerced. SQLite is used only by disposable differential oracles. The public
consumers are exercised with sqlite3.connect and dbapi2.connect vetoed, including
memory, and through core -> owned CP TCP -> disposable PostgreSQL. Missing readiness,
foreign owner, unknown outcome and dead CP refuse without retries, local paths or
empty-result fallback. Read-only handles refresh normally. This requires the same
existing physical records/prompt/readiness preparation; no new migration or clock
was introduced. Automatic constructor assembly, general listing/search, lifecycle
writers and the source-admission obligations above remain release gates.

## Physical transcript consumer family

Owner-bound messages.read_transcript, read_conversation,
read_resume_conversations, read_around, read_anchored_view, read_prompt_page and
read_session_timeline now consume original full message records rather than the
label-scoped projected message APIs. A runtime epoch observation precedes the
single four-clock/readiness/owner-fenced transcript cut; it is not a second data
selection. Neither observation retries unknown outcomes or falls back locally.
The existing original-message sequence and storage-class cells are mandatory.

The pure reducers preserve verified target ancestors (not future descendants),
explicit branch/delegate/reset boundaries, id order rather than timestamp order,
active=1 versus truthiness where the source distinguishes them, display removed
identities, archived originals, carrier/UID folding, original conversation repair,
sidecars, raw API content and source row identity. Resume computes model and display
from ONE source cut, including the source's session_meta exclusion for model replay.
Anchored counts measure the bounded window around the anchor, not all rows outside
it; bookends preserve the original raw content-length and role predicates.

Single-segment DISPLAY transcript reads preserve the original indexed versus legacy
read-only branches. When writable and an index is incomplete, the existing typed
transcript edit boundary atomically reconciles display slots/identities and returns
the page only after its verified ACK. Worker/native leases, sequence, session cells
and the other graph clocks are unchanged. Only proven revision_conflict recomputes;
unknown committed responses do not reread or replay. This is an existing GET-side
repair behavior, not authorization for deployment/import or a generic SQL callback.
Negative LIMIT/OFFSET retain the source's different SQL-backed versus Python-sliced
paging behavior. NULL timestamps never match in the indexed SQL tool-copy predicate.

Timeline and prompt-page reads never backfill the index: their original user-only
eligibility, indexed candidate choice, legacy partition keys, prompt preview,
representative anchor and count/page cursor cut are preserved separately from
conversation display folding. The original zero-limit timeline can raise IndexError
when a cursor cannot exist; the port returns a typed storage refusal instead of a
false empty page. Disposable original oracles, owned HTTP and actual core -> CP TCP
-> disposable PostgreSQL exercise this family with both runtime SQLite entry points
vetoed, including memory.

Required invariant: all supported production repository operations and their exact
joined transaction boundaries must be complete before automatic PRIMARY assembly.
This family does NOT satisfy that final gate. Constructor/general session mutation,
remaining catalogue consumers, worker session/transcript verbs, binding reset/end
joins, rewind/purge/reactions/event custody and orphan/non-TEXT source admission
remain on this SAME release card. No new CP schema is required for this family;
existing full original-message readiness/sequence plus original-session readiness
and four scopes must be prepared by the production owner. No deployment, import,
activation, service stop or claim that B3 is migrated occurs here.

## Original gateway and keyed catalogue selectors

Owner-bound sessions.list_gateway_sessions, session_ids_with_model_config_key,
recent_model_config_key_ids and last_active now share the existing authenticated
physical hydrated catalogue cut. Gateway selection computes MAX(started_at) for
EACH original nullable/storage-class routing key BEFORE platform/live filters;
all equal-newest rows survive. Source labels are not physical owners. Gateway
system prompts use their original hash JOIN while tool_names remains unresolved,
matching that consumer rather than the richer get() converter. Recency includes
all original message timestamps, not just active messages or the heartbeat, and
uses the original trusted epoch window and NULL fallback.

Keyed selectors preserve JSON1 strict validity, first duplicate label including
NULL, literal-NUL termination, JSON BLOBs, quoted/nested/array paths, negative-zero
indices, and lazy missing-member suffix evaluation. Iterative raw token traversal
retains valid depth-1000 and very large numbers without a recursive Python tree.
The bounded selector alone excludes compression-ended rows. A nonpositive bounded
limit is the original argument-only no-op before any CP read or path evaluation.
Other calls require readiness and never return a fallback empty result on failure.

Disposable whole-public-operation differential files and core -> owned CP TCP ->
disposable PostgreSQL cover these selectors under both runtime SQLite connection
vetoes. No new CP endpoint/schema/clock or production action is introduced. General
list/search/summary, other derived catalogues and the remaining write/join gates
above are NOT qualified by these four consumers; automatic constructor assembly
remains deliberately unchanged pending complete supported-runtime closure.

## Bounded mixed catalogue listing observations

Required invariant: list_sessions, summary and prefix resolution transfer no
owner-wide message corpus, prompt inventory, routing blobs or receipt bodies.
Keep original scalar storage classes, original row order and predicate inputs
for original observations; never invent them for typed legacy projections.
These read-only observations never authorize adoption or a later mutation.

Suggested mechanism: CP PR403's version-two POST
`/v1/coordination/runtime/sessions/listing/v2/metadata/page` inventories
physical-owner session metadata, original counter cells and aggregate physical
message activity. Core restores source_row_order before stable user-facing sorting in original-only
scopes. Mixed scopes retain physical page order for stable ties; a typed row's
source_row_order stays null, not an inferred SQLite insertion order.
SessionIdentity resolves exact/unique ASCII prefixes over all metadata
pages, not by passing a prefix to a session-scoped exact read. Metadata also
preserves complete parent visibility for backward/reset/conversation selectors.

Core requests up to 1000 metadata rows per page, within the deployed v2
contract and its existing response-byte budget; body-bearing message and receipt
pages remain capped at 100. This bounds cold-read round trips without warming
another process's cache or changing rollout readiness/canary deadlines.
`count_sessions` uses these same listing predicate observations (including
original receipt facts or explicit mixed-scope parent observations), without
fetching rich records, prompts or transcripts. Its display total is not an
exact-source/mutation cut. `count_by_source`, runtime catalogues and writers
retain their independent original-cut paths. Original-only count predicates
remain differential-tested against the public SQLite operation.

Only selected listing rows (and projected compression tips) request `record/read`
and `messages/page`. Prompt bodies are scoped to those records' references;
preview sorting uses original timestamps/IDs, not CP physical message cursors.
`receipts/page` is lazy, returning compact first-JSON1/last-Python lineage facts,
not complete receipts. Include-children listings and identity reads skip it.
Unknown, malformed, foreign or unready results refuse without SQLite fallback
or retry. Empty filtered receipt pages still follow a non-null cursor.

Pages and enrichment requests are independent owner/readiness-fenced MVCC
observations, NOT one coherent cross-request cut. Concurrent disappearance of a
selected rich record refuses instead of constructing an incomplete listing.
Exact-source binding validation, adoption and mutations retain their existing
original cuts and invalidation dependencies. Runtime admission catalogue reads
remain on their existing coherent runtime cut; this change does not qualify or
activate those independent callers.

The v1 enrichment contract remains original-only. Version-two metadata explicitly
distinguishes original/source_original/true from typed_legacy/
aurora_projection_not_source_original/false. Typed rows use a separate projection
decoder and observation-only compression selector with no validate method. Both
model_config markers and separate legacy_lineage_markers are observed for fork
exclusion without merging them into source config. Missing predicates, invalid
labels, corrupt non-NULL originals and CP409 propagate refusal, never empty data.

Only selected typed targets use original-cells/read and paginated
original-cells/messages/read. Typed timestamps and physical message IDs are
display observations, not source cells, source IDs or mutation preconditions.
Mixed scopes do not request original-only receipts: backward parent edges supply
an explicitly observational lineage, not receipt-validated authority. Exact-source
validation/adoption/mutation and runtime=True cuts remain unchanged. The literal
contract is CP docs/b3-mixed-listing-v2.md at f41d907b698e9922f49bc124cb06f429367361fa.
Source deployment or an HTTP200 alone does not prove live projects/tree caller
success; that remains a separate post-merge acceptance. Constructor assembly is
unchanged here.

## Original picker, workspace and skill-scaffold consumers

With an explicit physical owner, `picker_session_facts`,
`sessions_in_workspace` and `list_skill_scaffolded_sessions` consume bounded
original listing observations. These are real public operations, not
an alternate LocalStore facade or automatic PRIMARY assembly.

Required invariant: all picker roots, segment facts and reply candidates come
from owner/readiness-fenced original observations; a read-only handle must not repair
display indexes, allocate an epoch or publish clocks. Preserve physical-segment
reply eligibility, the newest-eight-by-ID cutoff before projection, structured
content decoding and compaction display projection (including tool calls).
Workspace membership retains exact repo-root equality and CWD fallback only for
NULL/empty roots, with SQLite's escaped ASCII-folding/NUL-terminated LIKE rules.
Skill-scaffold selection retains the first non-NULL-content user row by physical
timestamp/ID, not the first visible/active row; preserve raw title/content storage
classes, negative/zero LIMIT behavior and source insertion-order ties. Supported
empty results are not permission to return empty on a missing or unknown CP cut.

Suggested mechanism: `CatalogPicker` shares validated `CatalogListing` metadata
and existing side-effect-free preview, recency, JSON predicate and display
projection functions. The original SQL repository is used only as a test oracle.
The accompanying whole-consumer tests veto both SQLite connection entrypoints,
including memory, and exercise public methods through owned authenticated HTTP;
composed evidence also exercises the real CP route against disposable UTF8 PG.
Only requested segment/reply targets fetch message pages; workspace membership
uses metadata alone. No projected GET, unknown retry or local fallback is part
of these physical paths.

The listing search now preserves escaped literal percent/underscore/backslash
and pattern NUL termination in both title and ID queries, including compact-title
OR behavior. SQLite's malformed UTF8 reader consumes continuation runs with a
32-bit unsigned accumulator; preserve that wrap before codepoint classification,
not an unbounded Python integer or generic replacement decoding. Shared CWD
predicates retain that same reader.

CP PR299 remains a separately reviewed/CI/merged/deployed prerequisite; these
consumers introduce no new migration, copied ledger, shadow clock or deployment
authorization. Search launch-stub/cron/live-listing consumers still need original
runtime admissions, not the catalogue's delegation ledger. Remaining original
mutations and cross-domain joins, orphan/non-TEXT source admission and final
constructor selection are still release gates; this section does not qualify the
whole B3 store as migrated, merged, active or deployed.

## Original runtime catalogue and admission membership

The next source boundary closes physical-owner `search_sessions`,
`cron_run_identity`, `list_cron_job_runs` and `live_listing_facts` over one
`POST /v1/coordination/runtime/sessions/original-cells/catalog/runtime-read`.
This is a separate typed operation: the existing catalogue read wire shape stays
unchanged. Its delegation ledger is NOT runtime admission membership.

Required invariant: admission rows, including terminal rows and missing-target
rows, and original sessions/messages/receipts/prompts are one coherent cut.
Read-only calls allocate no epochs and publish no revisions. Empty, absent,
unready and unknown remain different outcomes. Preserve signed source sequence
values, first scheduler admission by sequence for identity, request-index order
for the listing's correlated execution, and JSON1 first-duplicate/object-path
semantics. `policy.request_json` alone is an intentional nested-document boundary;
JSON strings in `entry`, `policy` or `cron_job` are not objects to traverse.

Suggested mechanism: the CP extension keeps existing four-scope locks, fences
actual original session/message writers, then fences actual `runtime_admissions`
DML (including insert/delete phantoms), then reads original prompts/topics. These
short EXCLUSIVE relation locks serialize DML across owners but allow ordinary
reads; a bounded busy/deadlock refusal is storage_unavailable, never revision
conflict/retry authority. Runtime admission rows join the same digest and the
combined serialized 8MiB allowance, with a 10000-row membership bound. Core uses
side-effect-free reducers, no SQL engine, per-ID projected GET or retry/fallback.

Schema prerequisite: CP migration `080_original_runtime_catalogue.sql` adds
`original_runtime_admissions_ready DEFAULT FALSE` on the EXISTING authority
scope. No new ledger or clock is introduced. The extension must be separately
reviewed, pass exact-head CI, merge normally and be deployed by the preparation
owner before a future core activation. Runtime-read refuses unless this flag and
all existing domain/readiness scopes are ready; the older catalogue read needs
no new readiness flag and retains its contract.

Source mapping: original state.db `session_admissions` fields admission_id,
seq, principal_id, request_id, target_session_id and status map to EXISTING
`runtime_admissions` admission_id, seq, principal_id, request_id, session_id and
status under coordination_install_id/profile_home. Do not copy the B3 async
ledger here. Preparation must qualify full membership, explicit source sequence,
nullable native fields and physical ownership, and preserve/refuse unsupported
original TEXT/BLOB/NUL source cells rather than normalizing them. The readiness
flag is NOT set by reads, schema deployment or an empty query. This source change
does not implement or authorize the production importer. Parent preparation owns
online insert-only conflict/parity checks, mtime_ns/size data_fence quiet window,
atomic activation and postactivation catchup, without stopping services.

Whole public consumers and real core -> owned authenticated TCP -> disposable
UTF8 PG qualify the exercised matrices. Final constructor assembly, remaining
original mutation/cross-domain joins and source-admission qualification remain
open; no claim of full B3 migration, final merge or deployment follows.

## Original activity and workspace observation writers

The physical public touch_activity, clear_activity_labels, update_cwd and
publish_git_metadata now compute detached original-row transitions using the
existing four-clock/cut transcript edit boundary. CP prerequisite306 introduces
its closed session_observation operation; deploy/qualify that extension before
selecting these branches in final constructor assembly. No schema or readiness
is initialized here. State.db sessions last_activity_at/description/provenance,
cwd, git_branch/root and git_metadata_generation remain literal tagged original
cells, not decoded projections. All message rows, sequence, workers/native leases
and unrelated session cells remain unchanged. CP publishes projection, exact
original bytes, state event and authority revision inside the same transaction.

Touch advances both labels only with the original advancing timestamp predicate;
clear writes empty TEXT/unknown without erasing the activity clock. CWD claims
retain same-CWD enrichment, clear stale identity on moves and increment the
original generation. Git publication compares exact original CWD and generation.
A generation returned after INTEGER overflow can exceed SQLite's int64 binding:
the subsequent publication now refuses before HTTP rather than grant authority
by Python's equal integer/REAL comparison. Nonfinite/NULL original activity
values are retained; CP's mandatory timestamp projection cannot represent them
and keeps its prior lossy value. Physical readers never use that value instead
of the original cell. NUL text is retained in source cells, not inserted into
PostgreSQL TEXT/JSONB projections.

Missing targets retain public no-op results after qualified scope observation.
Read-only handles refuse first. Only proven revision_conflict may re-read and
recompute; a committed lost ACK/malformed reply/dead CP never falls back or
replays. Runtime SQLite including memory is vetoed in whole public consumers.
The actual original SQLite transaction oracles, real core/TCP/PG composition,
CAS/owner/readiness/rollback tests and assertion-killed mutants are evidence on
the same implementation card. Constructor remains unselected and an explicit
external release gate is still RED; no partial release completion is claimed.

## Never-drained queue accept-row retirement

The public retire_undrained_queue_rows now uses the existing typed physical
transcript edit read/replace boundary, with a side-effect-free original-row
reducer. No new CP route, schema, readiness flag or clock is introduced. Match
only the target session's active user rows whose strict JSON1 first-label
_queued_prompt value equals numeric one (including JSON true and REAL one,
excluding the JSON string "1"). Invalid/JSON5 documents are not markers. JSON
BLOBs, literal-NUL document termination, duplicate labels and unrelated malformed
UTF8 string bytes retain their original predicate behavior and source bytes.

The mutation changes only active to integer zero. It preserves every record as
history, message counters, transcript/runtime generations, ended_at/end_reason,
message sequence, unrelated sessions and all worker/native lease rows. The
original operation is mount-time retirement, not lease-controlled replacement;
live turn/compression locks are therefore neither cleared nor a refusal reason.
One authority revision acknowledges a changing plan; an idempotent second call
publishes nothing. Only a proven revision_conflict permits recomputation, never
unknown HTTP outcomes. Read-only/missing-owner handles refuse before HTTP, and
dead/unready CP refuses without SQLite (including memory) or local fallback.

Source mapping is original state.db messages.active/display_metadata/role and
session_id, retained in the already-required original message records. This
qualification covers admitted physical session/message cuts, not orphan source
rows that the current importer/runtime cannot represent. Whole-source admission
and orphan custody remain explicit final-release gates, as do remaining public
verbs and automatic constructor selection. Parent alone owns online insert-only
import/parity, data_fence, activation/catchup and quarantine. No deployment or
whole-store migration follows from this source port.

## Routing-host explicit-close recovery

reopen_if_explicitly_closed now reduces the original full owner cut and submits
only the target ended_at/end_reason clear through the existing transcript edit
CAS with the closed session_reopen operation. This requires the additive CP
original explicit-reopen prerequisite before final caller activation; no new
schema, readiness flag, importer format or clock is introduced.

Preserve automatic/compression/reset boundaries and any direct superseding
child, even when that child is ended. Parent-bound branch/delegate/reset markers
and tool children do not supersede; inherited markers do. Use strict JSON1 first
labels, BLOB and NUL predicate semantics. The original comparator binds a TEXT
parameter, not a TEXT-affinity column, so numeric marker 1 does not equal ID '1'.
A NULL end_reason returns the original str(None) result without mutation because
SQL equality does not match NULL. Preserve all raw storage classes.

Unlike ordinary reopen this verb performs no queue retirement, archive repair,
legacy-reset child stamping, generation bump or lease changes. CP rechecks the
closed plan and same-cut child predicate, then publishes projection, event,
original bytes and authority revision in one existing four-clock transaction.
Only proven revision_conflict permits recomputation. Unknown outcomes, dead or
unready CP and missing ownership never authorize local fallback or replay.
Whole public original-SQL oracles run with both SQLite runtime entry points
vetoed (including memory); real core/owned TCP/disposable PG and registered-code
mutants additionally qualify the composed boundary. Complete constructor and
remaining public/source-admission closure are still release blockers, not
established by this verb. No production import, activation or deployment occurs.

## Original compressor counter mutations

The public lineage setters for fallback/ineffective/overload streaks and recovery
deadline, plus atomic overload increment, now reduce the original owner cut and
publish through the existing transcript edit CAS using compression_counters.
The prerequisite CP validates one numeric counter change (deadline may be NULL),
unchanged messages/sequence/leases/workers, and publishes original cells, lossy
metadata, event and the authority clock atomically under all four graph clocks.

Source mapping: original state.db sessions.compression_fallback_streak,
compression_ineffective_count, compression_overload_streak and
compression_recovery_deadline, already retained in original_compression_cells.
Setter normalization matches the original Python rules. Increment preserves SQL
numeric-prefix arithmetic, negative retained values, REAL overflow and the
original int(RETURNING) conversion; a failed conversion publishes nothing.
The four matching public readers now use the existing original-record cut,
without prompt hydration or rich-record coercion. They preserve the original
per-column casts, negative clamp, malformed TEXT/BLOB defaults, missing-row zero,
infinite REAL deadline and conversion failures. Read-only handles remain valid;
missing owner or failed readiness never becomes an empty/default local answer.

No counter is read through a sanitized rich record and then independently set.
Concurrent increments recompute only after proven revision_conflict; unknown
commit outcomes never reread/replay. Dead/unready CP and absent ownership refuse
without runtime SQLite, including memory. Infinite original deadlines keep a
neutral lossy JSONB projection while retaining the exact REAL cell.

No new schema, readiness, importer format or clock is introduced. Deploy the CP
prerequisite before parent-owned final core activation, not as part of this card.
Public whole-file SQL-oracle cases, original getter round-trips, registered-code
mutants and core -> authenticated owned TCP -> disposable PG cover this boundary.
Constructor selection and the other lifecycle/source-admission gates above are
still incomplete on this SAME release card. Parent alone owns online insert-only
preparation, data_fence, atomic activation, postactivation catchup and quarantine;
this source release performs no production migration or deployment.

## Original physical transcript tail selectors

With an existing physical owner, the public active_message_ids,
active_watermark, latest_conversation_role, latest_dialogue_message,
latest_row_id and message_role operations now select raw rows from a single
runtime/transcript/read cut (preceded by the normal host-authority observation).
They do not decode a display transcript or restrict the eligible tail to fifty
rows. Active IDs include legacy/raw rows omitted by display projections; row
identity, role, raw content and ordering come from the original physical record.

Required invariant: the answer preserves the original whole public SQLite
consumer's row predicates, integer binding, raw-vs-decoded return values and
argument-only no-ops. The physical owner/readiness cut must refuse on dead,
unknown, unprovisioned or corrupt CP; no local or in-memory database may be
opened, and no HTTP failure may become empty history or trigger a reread.

Suggested mechanism: pure typed selectors over the existing detached transcript
cut. The text eligibility predicate removes ASCII space only (not Python's
Unicode whitespace), keeps NUL tails nonempty, and coerces BLOB only for that
predicate without converting the returned content. Integer arguments preserve
original int() normalization and signed-int64 binding bounds. Read-only handles
are supported; these operations neither repair a display index nor publish a
clock, receipt, row, sequence or event.

Source mapping: state.db messages.id/session_id/role/content/active, ordered by
physical id, to CP messages.original_record_cells (message-record-v1), scoped
through the existing session-record-v1 owner cut. This adds no schema,
readiness, importer format, shadow clock or CP extension. Parent online
INSERT ON CONFLICT DO NOTHING preparation must retain these original cells;
lossy message projections are not an import substitute. Existing readiness and
sequence requirements remain unchanged. These six reads do not qualify stored
spillover, events/notices, arbitrary-lineage cursor snapshots, the remaining
writers or constructor assembly. The full caller release is still incomplete.

