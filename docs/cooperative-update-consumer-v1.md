# CORE cooperative-update consumer proposal v1

DRAFT / DOCS ONLY / NO CAPABILITY OR ACTIVATION. Owning card
`t_34e37582ab2b4538`, author run `5aa09774-65c6-4067-8c0c-78c8f185b32b`.
Parent implementation `t_d723dfb5000e40a4` and Fleet stay unfinished. Independent
HIGH-RISK exact-head review, CP/daemon consumer agreement and CI are required before
normal contract landing; runtime needs its own review/proofs. Nothing here permits
production enrollment, source writes, restarts, provider traffic or spend.

## 1. Immutable inputs, authority and actual source inventory

The task's `master` branch is absent: exact remote discovery and clone refused it.
Actual private `softmax-universe/daveey-hermes` default CORE branch is `main`, audited
at `d82b2300a17b54b24f51814fac6d360dee5cce1a`; STATE is its separate `state` branch,
audited at `2d50f48c7bfa6b10f22496c1038de504b5ad95e6`. No branch renamed. Inventory
in `cooperative-update-source-inventory.json` records full source hashes and symbol
locations, not loaded-host attestation or an acceptance tuple. Supplemental
`cooperative-update-input-source-inventory.json` pins the seven actual effect/drain
files and selected symbols used by section5.3; duplicates supplement, not replace,
the original inventory and all share the SAME immutable source commit.

Read BOTH immutable CP129 documents at
`ecbbd8e80abd9f2bd920062b994e44f15892a16e`:
[safety](https://github.com/softmax-universe/daveey-hermes-control-plane/blob/ecbbd8e80abd9f2bd920062b994e44f15892a16e/docs/cooperative-update-checkpoint-contract.md),
[wire](https://github.com/softmax-universe/daveey-hermes-control-plane/blob/ecbbd8e80abd9f2bd920062b994e44f15892a16e/docs/cooperative-update-wire-v1.md),
[explicit independent APPROVE6180227257](https://github.com/softmax-universe/daveey-hermes-control-plane/pull/129#pullrequestreview-6180227257).
Frozen STATE oracle180–189/366–462 and Fleet27988/27996 remain binding.

Also read full daemon67 `c26aa82a2fdd67dc4c0a19c1aeb7650563de6e8c` and
[REQUEST CHANGES6181188986](https://github.com/softmax-universe/daveey-hermes-worker-daemon/pull/67#pullrequestreview-6181188986),
CP148 old `2f64c8284904291cfa520860991511547cb40877` and
[REQUEST CHANGES6181428571](https://github.com/softmax-universe/daveey-hermes-control-plane/pull/148#pullrequestreview-6181428571),
and revised CP148 `39dc326dd9860859877d027a7412816e369b2ff1`. The revised addendum
is a PROPOSAL, not inherited CP129 approval. CP151 is an unavailable private prefix,
not implemented consumer custody. CP alone owns HTTP/PG schemas. This document
PROPOSES explicit owning changes; it cannot silently extend CP or daemon wire types.

Actual seams (line numbers refer ONLY to the audited CORE SHA):

| Existing seam | Required later implementation, not present now |
| --- | --- |
| `hermes_cli/main.py:11–29`, `hermes_bootstrap.py:470–627`, `_launchers.py:39–101,470–540` | New pre-bootstrap script; ordinary import repairs/reexecs/dependency activation are too early for a CLI flag gate |
| `gateway/session_authority.py:1587–1632 initialize_session_authority` | CP U/C discovery BEFORE begin_epoch/recover/unattended settlement or endpoint/adapter startup |
| `agent/turn_tool_round.py:174–213 run_tool_round` | Complete real tools/persistence/guardrails first, snapshot before compaction/next model; explicit checkpointed verdict/finalizer |
| `agent/tool_executor.py:1421–1557` | Abandoned timeout workers may survive and error rows may look terminal; require actual joined/zero pending/unknown, not result text |
| `agent/chat_completion_helpers.py:1426+`, `agent/transports/chat_completions.py:487–572 build_kwargs` | Capture exact materialized NEXT request, not raw messages/tools; refuse unsupported reasoning/sidecars/overrides |
| `persistence/aurora/_admissions.py:161–227`, `gateway/session_authority.py:784–833` | Preserve original payload/digest and opt-in through actual admission, not snapshot self-hash |
| `hermes_cli/gateway_agent.py:763–832`, `main_query_file.py:9–36`, `gateway_chat.py:407–423` | Current oneshot submits a NEW ordinary prompt; not continuation; query replacement decoding cannot decode tickets |
| `run_exit_envelope.py:83–205` | Exit reporting is not launch authority or fsynced checkpoint intent; preserve worker-result custody separately |
| `hermes_cli/config.py:1862–1873,2102–2189`, `hermes_cli/runtime_provider.py:1268–1405` | Config can write/migrate/fallback; snapshot manifest producer must reject mutable/fallback/unknown resolution |
| `tools/schemas.py:30–47,102–145,339–382`, `tools/registry.py:152–182,778–853`, `agent/agent_init.py:976–1002,2022+` | Dynamic plugin/schema/handler discovery is not immutable registry; bind actual closure/approval policy |
| `pm/environments.py:261–290,599–670`, `pm/workspace.py:46–123` | Actual dependencies/plugin inputs/.pth/native closure, not uv.lock alone |

New CORE design targets: `hermes_cli/update_checkpoint_bootstrap.py` (stdlib-only
script, no package import before gate); `gateway/update_bootstrap.py` (restricted
handoff authority); `agent/update_checkpoint/{boundary,context,manifests}.py`;
`tui_gateway/cooperative_update.py`; `persistence/aurora/_update_checkpoints.py`.
No implementation files are added by this PR. Retired v1 modules/SQLite authority
must not return. Additional actual backend audit: `persistence/aurora/_backend.py:191–209`
constructs host-local LocalCoordination, while `_runtime.py:76–114` uses canonical
CP runtime epochs/recover. `_coordination.py:542–639` syncs turn leases to CP but
permits pre-creation404 pending-local leases. A cooperative eligible original MUST
have positively canonical CP admission/epoch/lineage/turn lease, with zero local-only
pending/unknown synchronization; local lease success is insufficient. CP unavailable
is not404/no U. Existing native unbound/local behavior is unchanged; no migration or
second SQLite authority is introduced by this contract.
`_worker_graph_coordination.py`/`_worker_graph.py` explicitly are source-only explicit
remote primitives, not selected by backend assembly; `for_worker_graph` is not proof
of a live canonical admission producer. CP coordination authority/worker-graph snapshot
replace APIs operate separate raw scope/epoch/lease tables. Owning CP must bind those
scopes to installation/profile guard/backstops before supported activation; no raw
snapshot receipt may replace OriginalCustodyV1 or bypass U/handoff checks. Unknown
caller/backend coverage keeps capability unavailable, not an inferred activation.
Global `updates.cooperative_checkpoint.enabled` defaults false;
ordinary native idle-only policy remains unchanged. Unsupported cooperative requests
refuse, never force/native/idle fallback. Genuine approvals are never bypassed.

## 2. Closed local types and measured launch policy

All types below are NEW PRIVATE proposal types. Upstream ArtifactV1, ProcessV1,
InstallationRef, PermitRef, BirthRef, LaunchRef, UpdateRef, CoordinatorRef, WriterRef,
ProposalRef and ReplacementRefV1 retain their owning exact forms; import by immutable
approved schema pin, not copy divergent definitions. D(x) is upstream canonical
JSON SHA256, strict duplicate/escape-equivalent-key, UTF8, finite, surrogate and
bool-as-int validation. Every printed field required unless `?`; null explicit;
unknown fields/variants refuse. UUID/SHA/ID retain upstream bounds. `Text` is exact
UTF8, max1MiB; path strings max256 UTF8 bytes (longer unsupported, not truncated).

`InodeV1={device_id:ID,inode:ID,uid:nonnegative-int,gid:nonnegative-int,
mode:"0600"|"0700"|"0644"|"0755",kind:"file"|"directory"}`.
Decimal device/inode strings must match fstat exactly; no path normalization repair.
`PinnedPathV1={path:ID,inode:InodeV1}`. Absolute canonical paths only, opened from
registrar-bound root dirfds with openat2 RESOLVE_BENEATH|NO_SYMLINKS|NO_MAGICLINKS
(or independently proved equivalent). Reject symlink/mount substitution and alien
owner/mode before use; no chmod of unknown objects. Ownership is authenticated
issuer's confined UID; parent directories must exclude ungoverned replacement.

`MeasuredLaunchV1={schema:"measured_launch_v1",launch:LaunchRef,
executable:PinnedPathV1,executable_sha256:SHA256,bootstrap:PinnedPathV1,
bootstrap_sha256:SHA256,artifact:ArtifactV1,artifact_root:PinnedPathV1,
dependency_manifest_sha256:SHA256,stdlib_manifest_sha256:SHA256,
configuration_schema_sha256:SHA256,perimeter_policy_digest:SHA256,
private_ticket_schema_sha256:SHA256}`.

Registrar fixes this record, interpreter/stdlib/native libraries and full read-only
package/dependency roots BEFORE admission. Python runs only fixed measured script
with `-I -B -S`; no PATH/shell/user site/.pth/sitecustomize/ambient PYTHONPATH,
bootstrap repair, mutable venv or executable overlay. Boot imports only measured
stdlib until registration. After gate, explicit exact sys.path roots are installed,
never ambient discovery. Read-only mounts/inode+content revalidation cover check-to-
exec/import races. New script cannot merely call ordinary `hermes_bootstrap` and
hope its side effects are harmless. Missing enforced exec/import perimeter refuses.
ArtifactV1 covers all actual code/launchers/schema/locks; dependency manifest covers
ALL executed Python, extension/shared libraries, transitive extras/plugin code and
stdlib files/modes. Generated launchers/build output receive separate measured
manifests. Git SHA/lockfile/source inventory alone is NOT loaded execution proof.

## 3. One-use private ticket, real runner/vetter paths and secrets

`LaunchTicketV1={schema:"private_launch_ticket_v1",ticket_id:UUID,
installation_ref:InstallationRef,issuer:LaunchIssuerV1,permit:PermitRef,
registration_id:UUID,public_request_id:UUID,public_request_digest:SHA256,
measured:MeasuredLaunchV1,authority:TicketAuthorityV1,paths:RunPathsV1|null,
command:CommandV1,environment_profile:"worker_v1"|"gateway_v1"|"control_v1",
secret_channel_id:UUID|null}`. Ticket digest = D(ENTIRE ticket), private only.
It contains no raw secrets, arbitrary argv, Python code, environment map or callback.

LaunchIssuerV1 is EXCLUSIVELY `{kind:"member",birth:BirthRef}` OR
`{kind:"controller",coordinator_ref:CoordinatorRef,controller_revision:positive-int}` OR
`{kind:"registrar",registrar_ref:RegistrarRef,bootstrap_revision:positive-int}`.
RegistrarRef and BrokerRef are the EXACT owning proposed CP148 section9.1 types at
`a384562e80504c13e6f7f5d4c4212d362fab556a`; they are NOT inferred from UID/bearer or fabricated BirthRefs. Its projected
process is birth.process, coordinator_ref.process or registrar_ref.process respectively.
Stage/public sender kernel credentials and pinned /proc birth MUST equal that process;
member registration, controller slot/revision or registrar bootstrap/revision must be
CURRENT. Worker/vetter/collector issuer MUST be the exact registered daemon parent,
never merely same UID. Ordinary persistent gateway/daemon starts require registrar,
never another member. Controller may issue only its CURRENT own source-helper ticket,
or an exact U-selected gateway handoff for that controller's installation/update;
no ordinary worker/daemon/collector starts. Controller recovery transfers control ONLY
and cannot issue on inherited writer. No fake BirthRef for a controller.

Initial registrar/broker custody adopts ONLY proposed CP148 section9.1's explicit
trusted-management bootstrap binding, bootstrap_receipt_v1, current RegistrarRef/
BrokerRef/bootstrap_revision and manifest-bound NON-CORE measurements. Registrar is
outside the executable member roster; initial provision is a bounded trusted root,
not a child self-attestation or installation capability proof. Bootstrap replacement
requires both predecessor absences/complete terminal history/no open intent or U;
active-U broker-only recovery uses its separate exact broker-recoveries commit,
retains registrar and ALL old debt, and forbids consuming/arming old-generation
permits. No automatic enrollment, root replacement or historical receipt launch.
These are NEW owning CP proposals needing independent review/adoption; until then
initial-start capability stays unavailable. Public nine broker methods unchanged.

TicketAuthorityV1 is exactly one of:

- `{kind:"worker",claim_request_id:UUID,worker_id:ID,run_id:UUID,card_id:ID,
  lease_token_digest:SHA256,hop:nonnegative-int,predecessor:BirthRef|null}`.
- `{kind:"vetter",claim_request_id:UUID,worker_id:ID,batch_id:UUID,
  runs:[{run_id:UUID,card_id:ID,lease_token_digest:SHA256}],
  hop:0,predecessor:null}`; runs sorted unique by run_id, max128.
- `{kind:"collector",parent_daemon:BirthRef,collection_id:UUID}`.
- `{kind:"gateway",profile_name:ID,home_key:ID,
  selection:{kind:"ordinary"}|{kind:"handoff",update_ref:UpdateRef,
  handoff_id:UUID,replacement_ref:ReplacementRefV1|null,
  expected_profile_handoff_revision:nonnegative-int}}`.
- `{kind:"daemon",worker_id:ID}` (persistent daemon birth, not worker child).
- `{kind:"source_helper",coordinator_ref:CoordinatorRef,
  controller_revision:positive-int,writer_ref:WriterRef,
  physical_intent_digest:SHA256,helper_ticket_id:UUID}`.

Lease hashes are private association evidence, never authority. Broker validates
actual receiving custody through trusted CP, exact worker/parent/claim/run and raw
lease equality over private secret channel; no caller-named run can borrow another
lease. Every runner quota/retry hop gets NEW permit/ticket/registration IDs and
revalidated target. Previous birth must be positively retired and prior receiving
custody still current before fresh hop. Unknown prior child/lease stays debt.
Vetter binds complete actual batch, not workspace's synthetic `vet-*` run name as a
real CP run. Collector needs no lease/provider and cannot use worker command.

`RunPathsV1={root:PinnedPathV1,work:PinnedPathV1,home:PinnedPathV1,
query:PinnedPathV1,query_sha256:SHA256,result_parent:PinnedPathV1,
result_name:"run-result.json",workspace_lock:PinnedPathV1}`.
root/work/home/result_parent are owned0700 dirs; query/lock owned0600 regular
files. work/home/query/result_parent are proven beneath root; result_parent=root.
Ticket pins held root/work/home/query/lock dir/file FDs, not path strings alone.
Query must be immutable/read-only for this hop and match exact UTF8 bytes/hash;
no BOM/replacement-decoding alias. Result MUST initially be absent, then created
atomically relative to held result_parent FD with fixed basename and0600. Reject
existing link/file substitution; never unlink an unverified path as cleanup.
Actual result-envelope format/canonical CP settlement stays existing worker owner.
Parent holds workspace lock FD through child retirement and result custody/cleanup;
child cannot unlock it or delete the workspace. Workspace reset/credential-seeding
and config rewrite finish BEFORE ticket creation; no hop mutates sealed inputs.

`CommandV1` is exactly one of:

- `{kind:"oneshot",provider_manifest_ref:ID,agent_manifest_ref:ID,
  query_sha256:SHA256,format:"stream-json",reasoning:ID|null,skills:[ID]}`.
- `{kind:"gateway",profile_name:ID,home_key:ID}`.
- `{kind:"daemon",worker_id:ID}`.
- `{kind:"collector",collection_id:UUID}`.
- `{kind:"source_helper",helper_ticket_id:UUID,physical_intent_digest:SHA256}`.

Worker/vetter require oneshot+RunPaths; other kinds require paths=null. Compatible
private adapter constructs fixed args from measured entry policy, not existing
arbitrary `command_builder`. Route/model/cwd/skills are validated against exact CP
lease and pre-existing manifests. `--yolo --ignore-rules` in today's native builders
is not permission to change a genuine approval policy; a bound implementation must
use exact registered worker policy or refuse. Uncaptured systemd/alternate launch,
automatic core-tools sync, home symlinked runtime/plugin overlays and arbitrary
custom builders make capability unavailable until measured and governed.

`SecretEnvelopeV1={schema:"private_launch_secrets_v1",channel_id:UUID,
ticket_id:UUID,issuer:ProcessV1,permit:PermitRef,
cp_bearer:string|null,leases:[{run_id:UUID,lease_token:string}],
credential_resolver_ref:ID|null}`. Max64KiB strict JSON, strings max8192 bytes,
leases sorted unique matching ticket's EXACT run set (empty outside worker/vetter).
NEVER hash/log/upload this envelope, bearer, raw query or raw lease publicly.
No owner-token field: broker obtains coordinator owner secret from its separately
protected owner context. Provider credentials stay normal private resolver, never
snapshot/ticket/public records. Raw secrets travel sealed in a private memfd only.
Broker/child reconstruct a closed environment, NOT `os.environ` copy:
PATH=/usr/bin:/bin, LANG=C.UTF-8, HOME/HERMES_HOME/TMPDIR/XDG_* pinned policy paths,
PYTHONDONTWRITEBYTECODE=1, HERMES_DISABLE_LAZY_INSTALLS=1; worker receives exact existing
HERMES_CONTROL_PLANE_RUN_ID/CARD_ID/LEASE_TOKEN, HERMES_AURORA_KANBAN=1,
HERMES_AURORA_CP_URL/HERMES_CONTROL_PLANE_URL, HERMES_RUN_RESULT_FILE, and CP token
aliases from the authenticated secret envelope. Vetter receives its existing
HERMES_VETTER_RUN=1 and synthetic batch workspace ID but no invented single-run lease.
CP URLs derive from bound config, not ticket. No HERMES_AURORA_PRIMARY/SESSIONS for
worker/vetter. Gateway profile env derives from its registrar binding. No credential
in argv, public receipts, error text, env diagnostics, /proc dumps or CI artifacts.
Seeded auth/.env and tools/skills/plugins/installs require measured immutable runtime
closure plus protected secret-store policy; today's native seeding is not approved.

## 4. Actual FD staging, ownership and ACK/bootstrap cuts

This section PROPOSES a private daemon-adapter channel; it DOES NOT add a tenth
public broker method or change daemon67's rejection of SCM_RIGHTS on public stream.
Daemon owner must adopt it explicitly before implementation. Public reserve_spawn
still uses its closed payload and request digest; ticket binds that SAME request.

Dedicated owned0700-dir/0600 AF_UNIX SOCK_SEQPACKET staging endpoint accepts ONE
strict message `StageV1={schema:"stage_launch_ticket_v1",ticket_id:UUID,
request_id:UUID,request_digest:SHA256,fd_roles:[ID]}` max4096 bytes plus rights.
SO_PASSCRED/SCM_CREDENTIALS and pinned actual issuer birth are mandatory on the WHOLE
packet, no truncation/extra ancillary. Kernel creator/sender must equal ticket issuer
and subsequent public reserve_spawn sender. Same capability/namespace/no-injection
policy as daemon67 ALL-fragment public authentication applies. UID alone insufficient.

`PrivateStageTicketV1` is exactly one of
`{kind:"core",launch_ticket:LaunchTicketV1}` OR
`{kind:"source_helper",launch_ticket:LaunchTicketV1,helper_ticket:SourceHelperTicketV1}`.
SourceHelperTicketV1 is the independently closed STATE type, not arbitrary JSON.
The single `ticket` memfd contains THIS container, never raw concatenation or a
second object guessed from fd_roles. kind=source_helper iff launch authority and
command are source_helper. StageV1.ticket_id, StageAck.ticket_id and ChildHello.ticket_id
are launch_ticket.ticket_id; helper_ticket.ticket_id equals
launch_ticket.authority.helper_ticket_id (a DISTINCT helper-use identity).
Both tickets MUST cross-equal installation, permit, registration, CURRENT controller/
revision, launch and writer association. launch authority.physical_intent_digest =
D(helper_ticket.intent) = helper_ticket.writer_ref.writer_intent_digest; helper intent
writer_id/generation/purpose/selected_source equal WriterRef. No optional inner waiver.
For this branch launch_ticket.measured.artifact = helper_ticket.state_artifact (EXECUTED
STATE code), while public selected_source = writer_ref.selected_source (CORE target).
These are deliberately distinct artifacts; CP/daemon must adopt exact loaded-helper
predicates, never silently compare STATE loaded_artifact to CORE selected_source.

`launch_ticket_digest` means D(ENTIRE inner LaunchTicketV1), private only.
Every StageAck/ChildHello `ticket_digest` means D(ENTIRE PrivateStageTicketV1), no
omissions; not the inner digest. Broker retains both immutable objects until settlement.
The later source-control physical request's ticket_digest is D(SourceHelperTicketV1),
NOT the container digest, and its ticket_id is the helper-use identity. Secret envelope
ticket_id binds launch_ticket.ticket_id; raw secrets have no public digest.

fd_roles is EXACT ordered array: ticket, secrets, root, work, home, query,
result_parent, workspace_lock for oneshot; ticket,secrets for ordinary non-oneshot.
Source helper uses EXACT ordered ticket,secrets,slot,artifact_root,source_exclusion,
mutation_latch,state_control under STATE's separately authenticated rights policy;
no additional opaque FD or source_helper_ticket FD is inferred. `secrets` is
always a sealed memfd: null secret_channel_id means a valid empty envelope with no
bearer/leases/resolver. ticket/secrets memfds must have F_SEAL_WRITE|GROW|SHRINK|SEAL
and exact bounded length; container ticket max256KiB (each inner ticket max128KiB).
Source helper receives only its STATE fixed mutation rights and dedicated channel,
never arbitrary source writer rights or CORE execution permission. Directory FDs are
O_PATH or O_RDONLY|DIRECTORY; query O_RDONLY, lock dup is validation-only (policy
forbids child flock/unlock). Broker independently fstats/validates ALL rights; received
rights are its duplicates. Unexpected count/type/role closes ALL rights and refuses
before consume.

`StageAckV1={schema:"stage_launch_ack_v1",ticket_id:UUID,
request_id:UUID,ticket_digest:SHA256,state:"staged"|"already_staged"}`.
It acknowledges private staging ONLY, not spawn/CP authority. Exact replay can report
already_staged without duplicate FD ownership; changed content/issuer conflicts.
No staging after consumed/tombstoned; old broker generation tickets never launch.

Lifetime: issuer retains originals until StageAck or definite refusal; after ACK
closes its memfd duplicates, retaining workspace/root lock custody. Broker owns staged
FDs until exactly one launch or irreversible cancellation; on launch duplicates only
explicit allowlisted FDs into child, close_fds=true, no other inherited sockets.
Broker closes its child ends after Popen, retains parent control endpoint+pidfd and
path custody until positive child retirement/result reconciliation. Child closes
secret FD immediately after constructing private state; no secret to stdout. Child
closes ticket input after validation, nonrequired directory FDs before dispatch.
No helper may inherit broker CP socket, ordinary start lock, mutable broker journal,
coordinator owner token, or live continuation permission. Socket EOF/parent death
before gate is refusal+exit; after possible external start it is unknown debt, not
regrant. Descriptors are not reusable permits, even when still open.

Broker Popen argv is fixed interpreter flags+measured bootstrap path and decimal
inherited FD numbers only; never prompt/token/env/code. Use pass_fds and no unsafe
multithreaded preexec_fn. The measured bootstrap sends over a dedicated private
seqpacket socketpair (no rights accepted) EXACTLY:

`ChildHelloV1={schema:"restricted_child_hello_v1",ticket_id:UUID,
ticket_digest:SHA256,permit:PermitRef,registration_id:UUID,process:ProcessV1,
measured:MeasuredLaunchV1,state:"restricted"}`.
Broker observes ProcessV1/pidfd/exe/root independently; self-report not attestation.
Before Hello/registration: only strict decoding, fstat/hash/measurement and private
control messages; NO CORE imports, endpoint/listener, provider/tool, ordinary epoch,
recovery, cron/bot/watch, claim, dependency repair or source mutation.

`ChildGateV1={schema:"restricted_child_gate_v1",ticket_id:UUID,
permit:PermitRef,registration_id:UUID,gate_id:UUID,
registration_operation_id:UUID,registration_receipt_digest:SHA256,
mode:"ordinary"|"update_control"|"source_control"}`.
Broker fsyncs gate intent; reads exact CP registration operation AND CURRENT binding/
permit/custody/proposal/U before issuing once. Hello+old registration receipt alone
cannot open gate. Child authenticates parent birth/socket and ACKs
`ChildAckV1={schema:"restricted_child_ack_v1",ticket_id:UUID,gate_id:UUID,
process:ProcessV1,state:"gate_received"}`; broker journals ACK. ACK is observation,
not durable execution grant. Replay never resends a physical gate to another child.

Ordinary worker/vetter/collector: gate only while current ordinary permit/custody
and no proposal/U/maintenance fence; never while registering late debt. Actual
claim/start checks must serialize with fence in owning CP/daemon implementation;
this contract does NOT infer that two stale GETs form atomic start permission.
Gateway ordinary gate still discovers U/C before epoch/recover/endpoints; a race
refuses through canonical writers. Selected gateway gate is ONLY update_control:
registration -> fresh union transition census -> allocate -> loaded attestation ->
installed/reinstalled exact current readback -> scoped authority. Only real C resume
may claim, reserve local one-launch latch, journal dispatch, obtain CP dispatch ACK,
then CP started exact receipt before provider/tool. Until U release/all C complete,
no unrelated endpoints/ordinary recovery/adapters/claims open. Historical receipt
never starts a task; missing scheduling is NOT fabricated success. Restricted
source_control never imports CORE and never runs providers; STATE physical gate is
separate. Persistent daemon child gate permits only its measured daemon startup,
not an agent under a fake gateway member or source-helper label.

Crash cuts retain debt: before staging ACK reconcile same IDs, no spawn; after CP
consume/before local fsync no Popen; after durable local launch_armed/before Popen
is possible-launch debt, not NoSpawn; after Popen/before Hello or registration is
unknown unless positive contained birth evidence; after registration/gate/ACK loss
read exact history/current state, never respawn or resend permission from history.
Use revised CP148 distinct cancelled-consumed versus revoked-unconsumed branches,
never reset issued. BOTH-role retry/new handoff requires fresh ticket/birth IDs.

### 4.1. Owning ordinary barrier-arm proposal and exact child consumption

This revision adopts the ordinary-start proposal in CP148
`9d2108437dd44ad48751cc0a99d0d56f432c01fe` section9.7, superseding the prior
85b509ff WIP pin. This is an UNAPPROVED proposal, not inherited4b5c1e8 review.
CP129 remains the unchanged base. Daemon67
`cfa77e80ea051b9f929877b363f57fe88ffb8800` sections5.2/5.3 explicitly adopt
our prior90dad83/STATE5ced9cb and publish exact LocalOrdinaryGateIntentV1,
DaemonGateSnapshotV1/LaunchReservationV1 and prospective mirror invalidate/ACK/publish
protocol. CORE adopts those PRIVATE closed shapes/digest/FD and lifetime mappings
by immutable pin, not copied divergent definitions. The ENTIRE aafb9f3..cfa77e8
diff was read on top of the fully read aafb9f3: current daemon also adopts CP9d21084,
registered-intent local census candidate (NOT CP publication), required observation
authority, same-U same-source refresh, single named publication edge, explicit idle
broker root recovery and correct persistent-original category. Its new per-daemon
candidate scheduling lane never blocks maintenance/debt/retirement, and invalidate
consumes that attempt permanently; no fresh task for a historical arm. Mirror session
starts with invalidate expected0, ACK1, publish expected1/result2; retired sessions
never regain authority. These exact PRIVATE semantics are adopted, not a new CP API.
CP+daemon acknowledgement of the NEW CORE journal is still required before review.
No opaque callback, registration ACK, two GETs or this CORE text substitutes for it.

For ordinary gateway/daemon/worker/vetter/collector ONLY, after restricted Hello and
canonical registration, broker uses CP-owned
`POST /v1/runtime/update-installations/{I}/permits/{permit_id}/arm-barrier` with the
EXACT ManagementEnvelope/payload and OrdinaryBarrierReceiptV1 in that section.
CORE imports its approved schema by pin rather than restating/loosening it here.
Permit, observed process, registration operation/digest, one-use ticket_id/gate_id,
current permit/membership/bootstrap/issuer and actual receiving custody all bind the
same launch. Worker/vetter custody binds the COMPLETE canonical current run/batch,
claim/worker/lease; SHA256 uses exact UTF8 raw lease bytes, not a normalized alias.
Collector/persistent member custody is null. source_helper and selected gateway are
EXCLUDED from this route and retain source_control/update_control respectively.

The ordinary arm receipt is a SEPARATE private broker association. ChildGateV1's
registration_operation_id/digest STILL identify registration, not arm. No optional
arm field, extra public broker method or historical-gate fast path is introduced.
Before send, broker validates exact arm operation plus CURRENT permit/birth; both
are necessary, neither is a repeatable delivery permission. Child sees its unchanged
closed gate only over its measured parent-owned channel, and independently validates
exact ticket/permit/registration/mode/parent birth and its own one-use local latch.

There are two explicit serialization domains, not a fictitious distributed mutex:

- CP installation guard serializes controller-intent registration, ordinary issue/
  consume/arm and proposal/prepare. A nonterminal controller intent ALREADY denies
  ordinary start before local deny. Intent/proposal first refuses arm; arm first
  retains exact registered child/permit in EVERY later census. Subordinates MUST
  positively retire before a positive zero-subtree census. Already-initialized
  persistent original gateway/daemon remain declared LIVE members until actual
  pause/daemon-maintenance cuts; ordinary gate history is NOT a reason to retire the
  active original pre-prepare. Uninitialized gateway startup debt must retire: its
  late initial epoch after controller-intent registration refuses under same CP guard.
- Before CP arm, local broker reserves a gate task under its metadata mutex with
  exact daemon maintenance/reservation identity. HTTP and durable gate-intent fsync
  occur OUTSIDE that mutex. Under the SAME mutex as begin_update pending-deny,
  revalidate task/broker birth/current private maintenance and reservation snapshot,
  then perform at most ONE bounded `send(..., MSG_DONTWAIT)` seqpacket operation and
  consume the task before releasing the mutex. No HTTP/fsync/slots-lock wait/spawn or
  blocking socket operation occurs while held. Pending-deny wins => no packet, even
  after CP arm; send wins => child is possible execution debt, not stopped by deny.
  begin_update sets pending-deny BEFORE its outside-lock fsync; failed durability
  keeps pending-deny/unavailable. CP proposal follows durable deny readback only.

Actual daemon pending/active/unknown reservation and original maintenance fence span
spawn/Hello/registration/arm/gate/ACK/retirement, not merely Popen or registration.
If this all-path custody cannot be established, ordinary capability is unavailable.
A child receiving a gate later than proposal is NOT magically revoked: an already
sent subordinate/uninitialized startup gate remains debt preventing positive prepare
until retired; initialized persistent originals use declared live census custody. Actual
worker/vetter provider dispatch still requires existing receiving lease/maintenance;
ordinary gateway independently discovers CP U/C before epoch/recover/endpoints.
No active-worker checkpoint or ordinary card/result-custody policy changes here.

Child consumes a valid gate exactly once in its current process, ACKs once, closes
restricted transport when appropriate, and never treats another message/history as
permission. Definitive EAGAIN/no-send consumes this local task as well: retire this
child positively; a fresh launch needs fresh legal permit/ticket/gate IDs. Ambiguous
send, ACK loss or parent death after possible send stays possible-execution debt.
Broker restart never replays an old gate or infers a no-send from missing ACK. Read
history/current state only to drain/retire/reconcile, never reopen execution. Before
possible send, a definite veto still requires positive restricted-child retirement;
no cancellation of a registered birth by relabeling it revoked-unconsumed.

The ordinary gate algorithm above cannot authorize source selection, inherited W,
C resume, approval or provider activity under U. Those need their separate exact
current canonical and physical cuts. Runtime tests must exercise BOTH CP winners,
BOTH local mutex winners, delayed fsync/arm/gate/ACK, changed receiving reservation,
no reservation drop, restart replay silence and positive retirement before prepare.
Document models are not evidence that the actual broker implements these cuts.

## 5. Canonical opt-in, original digest and supported ingress proposal

Canonical immutable per-request payload field is NEW `cooperative_update_v1` with
STRICT boolean type; absent/false = opted out. Only literal true present on the
ORIGINAL admitted payload before hashing is eligible; global enable alone cannot
opt in. No metadata/config/marker/auto_continue alias, late PATCH, queue edit, steer,
resume, current toggle or historical approval can upgrade an existing admission.
Malformed values refuse before durable acceptance; false/absence are preserved,
not normalized into each other. Opt-out turns get NO pause event/request.

Actual CP runtime.py:924 digest MUST stay exactly
D({target: session_id, payload: {input: ORIGINAL_PAYLOAD, intent: ORIGINAL_INTENT}}).
Do not replace with D(payload), SnapshotV1 or SQLite retry_input's stripped-client
fingerprint/surrogatepass rule. Existing CP PATCH can replace payload_json without
changing payload_digest; serializers omit digest. Owning CP must persist immutable
original input+intent+target+digest BEFORE any mutable projection and expose a strict
private read view. Old rows without provable original/opt-in are ineligible, never
backfilled with inferred true. New mutable projection/compaction cannot alter origin.

Proposed private read view:
`OriginalAdmissionViewV1={schema:"original_admission_view_v1",profile_name:ID,
session_id:ID,admission_id:ID,principal_id:ID,original_request_id:ID,
intent:"queue"|"steer"|"redirect",original_payload:SupportedPayloadV1,
payload_digest:SHA256}`. It supplements, not changes OriginalCustodyV1's preimage.
CP owns route/storage extension and exact-head review; no new route guessed here.

`SupportedPayloadV1={text:Text,cooperative_update_v1?:bool}` is the deliberately
LIMITED checkpoint-eligible original payload. Additional native_text_v1/api_turn_v1/
local_automation_v1/cli_turn_v1/surface/display/attachment/voice/plugin/hosted metadata
are NOT silently discarded to fit it. Such admissions retain existing semantics but
make that active turn ineligible. If enabled ingress cannot safely record its full
accepted input/revision or refuse it truthfully, INSTALLATION capability is false.
This is not a general replacement for current rich payload schemas. New eligible
families need owning closed schema/review. Text-only REST/RPC/TUI/CLI transports may
produce this exact payload only when no hidden execution/context sidecars exist.

Proposed all-ingress PRIVATE durable action type (not an existing HTTP API):
`InputInboxV1={schema:"cooperative_input_inbox_v1",input_id:UUID,
profile_name:ID,session_id:ID,principal_id:ID,origin_process:ProcessV1,
producer:InputProducerV1,local_sequence:positive-int,action:InputActionV1}`.
producer is {kind:"rpc"|"rest"|"tui"|"cli"|"messaging"|"desktop",
instance_id:UUID}; server validates authenticated producer provenance, not caller
self-asserted human status. Automation never marks human activity. action is EXACTLY:

- `{kind:"typed_activity"}` (no content, current human draft heartbeat).
- `{kind:"submit"|"queue",request_id:ID,intent:"queue",payload:SupportedPayloadV1}`.
- `{kind:"steer",execution_generation:positive-int,text:Text}`.
- `{kind:"redirect",execution_generation:positive-int,text:Text}`.
- `{kind:"replace_queued",admission_id:ID,request_id:ID,payload:SupportedPayloadV1}`.
- `{kind:"steer_queued",admission_id:ID,execution_generation:positive-int}`.
- `{kind:"interrupt",execution_generation:positive-int}`.
- `{kind:"approval_reply",execution_generation:positive-int,prompt_id:ID,
  choice:"once"|"session"|"always"|"deny"}`.
- `{kind:"clarify_reply",execution_generation:positive-int,prompt_id:ID,answer:Text}`.

Approval choices must ALSO belong to the exact live genuine prompt's offered set and
existing authorization/subscriber/generation policy; no update can mint a prompt,
change choice scope or release another hold. Unsupported richer clarification/edit/
media/control actions cannot be parsed permissively; refuse cooperative capability
or use a separately reviewed closed family. Don't accept and then drop their bytes.

Activity payload_digest=D(ENTIRE InputInboxV1), distinct from original admission
digest. input_payload_ref references that immutable inbox row (null only for draft),
not an arbitrary external blob. Submit/queue/replace acceptance, original admission
insert/cancellation, input revision, CP-clock activity and abort_requested/fence decision
MUST be ONE CP transaction under wire8 guards. No second HTTP activity call around
an independent admit. Reply/control activity is recorded before local action, with
current genuine authorization revalidated at delivery; queued under U cannot steer
C, call hard interrupt or auto-approve. After apply new content is queue-only until
original settles; approval authority stays genuine, not transformed into a submit.
The exact owning acceptance/consumption routes/envelopes are now CP148 section9.4,
adopted below; these PRIVATE types cannot shadow or independently extend those routes. Duplicate input_id/exact bytes
returns same acceptance; altered identity conflicts. Transport retry uses same IDs.

`InputAcceptanceV1={schema:"cooperative_input_acceptance_v1",input_id:UUID,
input_digest:SHA256,profile_name:ID,revision:nonnegative-int,
accepted_at_us:nonnegative-int,disposition:"recorded"|"queued"|"deliverable",
admission_id:ID|null}` is private canonical response proposal. It is not execution
permission. The owning section9.4 delivery tombstone/CAS plus CORE local one-use latch
prevent repeated local control execution; lost ACK never repeats an uncertain approval/interrupt. No local
"keypress" authority: pending CP ACK blocks local eligibility and UI says pending.

### 5.1. Owning CP original/inbox/delivery adoption (proposed immutable input)

This revision adopts proposed CP148
`a384562e80504c13e6f7f5d4c4212d362fab556a` section9.4, NOT an invented CORE route and
NOT approval of that draft. The owning types above agree byte-for-byte in field names,
optional flag/strict types and original digest; CORE MUST import its approved schema
pin, not maintain a divergent decoder. All integers additionally adopt its section9
bigint ceiling9223372036854775807 with exhaustion refusal before mutation.

- Original producer is the actual canonical admission insertion, storing exact target,
  original payload, original intent and EXISTING digest atomically before projections.
  `_admissions.py` reads owning `GET /v1/admissions/{admission_id}/original` wrapper
  `{original:OriginalAdmissionViewV1}`;409 original_unprovable/old absent origin means
  ineligible, never reconstructed from mutable payload_json. Rich originals remain
  native/ineligible, never stripped to text. Snapshot eligibility independently checks
  OriginalCustody/lease/lineage/boundary/manifests; view equality alone is insufficient.
- ALL supported bound ingress constructs ONE InputInboxV1 before any effect and calls
  owning `POST /v1/runtime/input-activity/{input_id}` exact protocol/operation_id/
  installation_ref/input/input_digest envelope. Path and inner IDs match; digest is
  D(entire inbox), not original admission digest. Pending adapter stores same IDs/bytes;
  no admission HTTP before/after this call. Submit/queue receipt admission_id is the
  single CP-created immutable admission; replace_queued never edits original bytes.
- Retrying uncertain acceptance uses SAME operation/input IDs and exact bytes, then
  owning GET acceptance/current delivery; immutable accepted disposition is not current
  permission. First or replay ACK never advances a local effect latch. Transport error
  remains visibly pending and prevents local pause eligibility; it is not acceptance.
- Draft typed_activity has no content/admission and no delivery. Submit/queue are already
  materialized by CP and have no local delivery. Queued replacement is atomically
  materialized only at CP delivery claim after current target/principal/U validation;
  there is no local replacement side effect to repeat. Adapter updates UI only from
  authoritative target/new-admission readback, never mutable original rewriting.
- Steer/redirect/steer_queued/interrupt/approval_reply/clarify_reply await actual
  executor delivery, not immediate local application. Receiving process uses owning
  `POST .../{input_id}/delivery` exact claim/started/finish tagged payloads and
  InputDeliveryV1. It claims only canonical revision/input_id order on its actual
  profile/epoch/execution generation with no U/unfinished C ownership. A stale target
  refuses, never retargets. After first claim, fsync a local intent keyed by delivery_id
  before started CAS. Read exact winning started operation+current delivery before
  real effect; reserve local single-use action under the same per-session control
  mutex as the target generation/prompt. No network/fsync while holding that mutex:
  reserve pending identity, perform durability/CP outside, revalidate before effect.
  If the target/genuine authorization no longer matches BEFORE any pending/durable
  arm, durably tombstone and finish refused; after an arm never assert never_armed.
- Actual prompt owner revalidates principal/subscriber/offer/choice scope and generation
  under existing authorization gates IMMEDIATELY before approval/clarification effect.
  CP acceptance/started is NOT prompt authority. Record local effect outcome and
  complete drain/terminal per section5.3, then finish with exact CP settlement.
  A possible effect followed by lost ACK is UNKNOWN unless the same live executor
  positively proves return/drain plus durable terminal;
  history/duplicate UI trigger never executes it again. New process/epoch cannot
  reclaim started delivery. Missing journal or ambiguous crash never implies refusal
  or grants another approval. Keep local tombstone+CP delivery history indefinitely
  while replay is possible. These local paths are later implementation obligations,
  not claimed to exist today.

### 5.2. Exact CP input-effect exclusion and private content adoption

This revision adopts ENTIRE proposed CP148
`9d2108437dd44ad48751cc0a99d0d56f432c01fe` section9.4, superseding section5.1's
older input for delivery semantics. It addresses independent exact4b5c1e8
[REQUEST CHANGES6182049710](https://github.com/softmax-universe/daveey-hermes-control-plane/pull/148#pullrequestreview-6182049710)
R2/R6 as a PROPOSAL, not approval. No CORE extension of its HTTP wire is introduced.

For LOCAL controls claim atomically retains the ENTIRE InputDeliveryV1 as an
installation-wide effect exclusion. Claimed/started/unknown exclusions prevent ALL
prepare/pause/quiesce/apply, under the SAME canonical installation/complete-profile
guards, irrespective of recent-input horizon, session or input revision age. Claim
wins => no prepare until positive settlement; prepare wins => no claim/start, input
stays queue-only. Submit/queue/draft need no local delivery; queued replacement is
CP-materialized at claim with state delivered/input=null and no local exclusion.
No local replacement callback, original mutation or second admission is authorized.

InputDeliveryOperationV1 finish has REQUIRED settlement:InputEffectSettlementV1.
Import that EXACT closed CP type, including local_journal_id, terminal_sequence,
outcome, effect_state and delivery_tombstoned:true; D(entire fact), not a naked hash.
Delivered requires started/completed; refused requires positively never_armed from
claimed OR started. SAME live registered executor finishes its exact exclusion.
Unknown/dead/lost-journal effects remain debt; no TTL, epoch, takeover or retirement
clears it. CORE does NOT propose a new debt-clearing route. Local terminal-before-CP
release ordering is specified in section5.3; CP alone owns the canonical CAS.

ALL delivery POST successes use EXACT required fields
{delivery:InputDeliveryV1,state:"claimed"|"started"|"delivered"|"refused",
input:InputInboxV1|null,replayed:bool}. Claim replay returns bytes only while the
CURRENT private predicates hold; started/finish input is ALWAYS null. Public operation
projection is EXACT {delivery,state}; input GET includes NO action/text. Lost first
claim ACK is recovered with the SAME claim request/IDs plus current delivery, then
CP-owned read-only POST
`/v1/runtime/input-activity/{input_id}/deliveries/{delivery_id}/content` with EXACT
{protocol:"cooperative_update_v1",delivery:InputDeliveryV1}, success EXACT
{delivery:InputDeliveryV1,input:InputInboxV1}. No new operation_id or claim is minted.
Both path IDs/ENTIRE delivery/digest/current live executor/epoch/generation/target/
principal, no U/unfinished C, state claimed|started and retained exclusion must match.
Refusal/error/terminal/unknown returns no bytes. Content fetch/replayed claim NEVER
advances the local latch or permits another invocation. Secret input bytes stay private.

### 5.3. CORE-owned durable delivery journal and actual effect-drain mapping

Design target `gateway/cooperative_input_delivery.py` is NEW, not present production
code. It owns the only supported bound local delivery adapter; all busy/RPC/native
controls must converge before touching existing latches/prompts/agent methods. No
opaque 'execute once' callback is a qualifying implementation. This section closes
PRIVATE local types only; CP InputDeliveryV1/InputEffectSettlementV1 stay unchanged.

Each measured executor owns one fresh journal UUID/process, never adopted by a new
process. Verified held dirfd parent0700/file0600, no symlink/replacement, strict
four-byte big-endian length plus canonical UTF8 JSON <=128KiB/complete record:

`InputEffectEventV1={schema:"core_input_effect_event_v1",local_journal_id:UUID,
sequence:positive-int,previous_digest:SHA256|null,executor:ProcessV1,
delivery:InputDeliveryV1,target:InputEffectTargetV1,event:InputEffectEventBodyV1,
event_digest:SHA256}`.

`InputEffectTargetV1={session_id:ID,principal_id:ID,
action:"steer"|"redirect"|"steer_queued"|"interrupt"|"approval_reply"|"clarify_reply",
queued_admission_id:ID|null,prompt_id:ID|null}`. Exact immutable inbox projection:
queued_admission_id nonnull ONLY steer_queued; prompt_id nonnull ONLY reply actions.
Session/principal/action/target must match immutable input; delivery.input_digest
binds ENTIRE inbox. No text/answer/choice/credential/raw input is stored in this
secret-free journal. The journal is still PRIVATE; no public receipt exposes it.
Executor equals delivery.process/current registered actual sender. Epoch/generation
come ONLY from exact delivery, never a mutable target rewrite.

InputEffectEventBodyV1 is EXCLUSIVELY:
- `{kind:"intent",task_id:UUID,claim_operation_id:UUID,claim_request_digest:SHA256}`.
- `{kind:"started_observed",task_id:UUID,started_operation_id:UUID,
   started_request_digest:SHA256}`.
- `{kind:"effect_armed",task_id:UUID}`.
- `{kind:"call_returned",task_id:UUID}`.
- `{kind:"terminal",task_id:UUID,settlement:InputEffectSettlementV1,
   drain:InputEffectDrainV1|null}`.

`InputEffectDrainV1={schema:"core_input_effect_drain_v1",
target_generation_returned:true,all_effect_tasks_joined:true,
no_pending_control_or_handoff:true,genuine_resolution_returned:true}`.
These literal booleans require actual observations described below, NOT elapsed time
or a generic future-done count. Unsupported/unknown drain refuses settlement. This
conservative v1 waits for the ENTIRE targeted generation and its input-caused work;
it does not attempt early per-message semantic drain. A corrected generation is
therefore not checkpointable while this exclusion remains. Opt-in is not a promise
to checkpoint every turn. Refusal before any arm needs no generation drain.

Sequence starts1/previous=null then increments exactly1 across this journal; previous
is prior event_digest. event_digest=D(entire record EXCLUDING ONLY event_digest).
All fields required/closed, strict upstream bounds plus bigint. All records for D
keep exact same journal/process/target/task_id, at most one of each nonterminal kind
and at most one terminal (required before CP finish; unknown histories stay unfinished).
Intent binds exact CP winning claim operation+current delivery;
started_observed binds exact CP started operation+current delivery. No fake events
for CP-only queued replacement. call_returned follows effect_armed and records only
positive normal invocation return, NEVER asserts deferred work has drained. Terminal
contains exact settlement; its local_journal_id/terminal_sequence equal THIS journal/
containing sequence, delivery equals ENTIRE D. No event digest is in settlement, so
D(settlement) and enclosing event digest are distinct/nonrecursive. Delivered terminal
requires call_returned, drain nonnull and completed; refused terminal requires NO arm
or pending arm anywhere in complete history, drain=null and never_armed. Outcomes
cross-equal CP settlement. No second terminal/reset/vacuum while IDs are replayable.

Local ordering and single task ownership:
1. Claim commits exclusion BEFORE any local effect. Lost ACK before intent uses SAME
   IDs and CP private fetch; no content authority is inferred from public history.
   Under per-session short input-delivery latch reserve the exact target generation/
   prompt and sole task_id; perform journal intent fsync file+directory OUTSIDE latch.
   Revalidate same reservation before publication. No agent/prompt/latch side effect
   occurs yet. A racing target change can only cause definite pre-arm refusal.
2. Obtain CP started outside latch; require winning exact operation AND CURRENT D/
   exclusion in same live process. Fsync started_observed outside latch. Under latch
   revalidate immutable target, same task, actual current genuine principal/subscriber/
   prompt offered-set and no local stale/pending refusal. Native prompt authorization
   and request-ID CAS still apply at invocation; CP ACK never approves a prompt.
3. Arm and definite refusal contend on SAME latch. Reserve arm_pending irreversibly
   against refusal/other tasks, release BEFORE effect_armed fsync. While durability is
   unresolved, no task may invoke or terminalize refused. Reacquire, require same
   pending identity/current target/task; publish one-use live invocation reservation
   ONLY after durable arm. Release before invoking exact control ONCE. No metadata
   latch spans fsync/HTTP/callback/wait. A changed target or fault after arm yields
   unknown debt/no invocation, NOT a forged never_armed refusal. CP exclusion remains.
   The existing native control's authorization/CAS must itself revalidate at its
   mutation edge. A pre-call read is not a replacement for native prompt arbitration.
4. Definite refusal winning before ANY pending/durable arm tombstones task under same
   latch, keeps it unavailable while terminal fsync happens outside latch, revalidates
   then publishes irreversible terminal. ALL delayed closures and callbacks must CAS
   this same task before arming; terminal makes them permanently ineligible. Fsync
   failure means no CP finish/refusal, not permission to clear the exclusion.
5. After actual positive return, fsync call_returned outside latch. False/exception/
   ambiguous return after arm is conservatively unknown; never relabel it refused or
   fabricate delivered. Successful return alone is NOT delivered terminal. Retain
   exact generation/prompt/task pin until complete drain below. Under latch reserve
   terminal delivered and tombstone ALL future invocation rights, fsync terminal
   outside latch, then revalidate publication. CP finish is sent ONLY afterward with
   exact stored settlement. Retain terminal/operation identity for ACK loss; duplicate
   finish sends same bytes and NEVER invokes again. A successor cannot finish this
   process's fact, even if it can read the file.

Actual source mapping, audited at section1's immutable source (also in inventory):

| Existing effect path | Required later adapter/drain behavior |
| --- | --- |
| `session_busy_controls.correct:193–238`, authority `steer_agent:1085–1101`/`adopt_agent:1103–1122` | Voice-stop/managed/native branch cannot bypass inbox. Pending steer/stop adoption is DELAYED effect, not completed on status queued. Bind adoption work to same D/task/generation; no untracked text-only callback after terminal. |
| `agent/interrupt_control.py:310–384,391–432` | steer buffers; redirect may delegate to native Codex, yield tools, cancel model or buffer redirect. Positive return is NOT drain. Track all such work until joined, target generation returned, and no pending/requeue/leftover/handoff remains. Native/external responder without observable completion is unsupported, not assumed synchronous. |
| `agent_runtime_helpers.apply_pending_steer_to_tool_results:3162+`, `turn_finalizer:904–914` | Draining text may be requeued, and finalizer returns pending_steer for NEXT turn. Neither drain nor finalizer alone proves no later effect. Bound adapter keeps exclusion across canonical handoff or refuses support if it cannot prove complete custody; it NEVER drops accepted bytes to declare zero. |
| `session_queued_controls:123–192` | Existing steer transfer performs CP admission mutation then agent steer/revert. Bind exact original queued admission/current generation and retained transfer custody; do not invoke this whole producer twice after InputDelivery claim. Any required canonical mutation remains in owning CP custody, not a new local SQL authority. |
| authority `interrupt:1025–1055` and `InterruptControlMixin.interrupt:163–270` | Includes pending_stops, background wake, compression fences, model abort, tool/child fan-out. Keep pin until generation returned and ALL input-caused callbacks/abort/fan-out work drained/joined. Existing event lock or request_hard_interrupt return alone is insufficient. |
| authority `respond:1164–1178`, `PendingControls.respond:76–112` | Revalidate actual live subscriber/principal/generation/prompt/choice. Exact native resolver request-ID arbitrates competing taps. Prompt event, remote responder and awakened waiter can cause later work: wait for genuine resolution return, target generation completion and its joined effect work. Merely removing prompt from UI is not drain. Secret/sudo/edit/rich clarify families remain unsupported. |

The new adapter must observe actual executor completion AND pending_steers/stops/
redirect buffers, queued transfer/requeue/finalizer follow-up custody, genuine prompt
waiters, tools/subagents/remote callbacks and generation pins. A new generation may
not inherit this delivery/task; queued follow-up custody must be settled/proved with
no pending local control before release. Any unjoined/escaped task or unknown ownership
keeps exclusion and cooperative eligibility unavailable. This contract deliberately
provides NO synthetic successful drain based on method names or UI response.

Crash cuts: claim before intent => CP exclusion survives; same live process can recover
exact claim, dead process cannot execute/settle. Intent or started before arm => ONLY
same live original task with complete verified journal/current CP may resume toward
one arm OR terminal never_armed; duplicate request handler cannot create another task.
Missing/uncertain arm/partial record/corrupt journal => unknown/unavailable. Durable
arm BEFORE call, call before return, return before drain/terminal => no replayed call,
retain unknown until SAME live executor positively proves completion/drain. Terminal
before finish => only identical finish retry; finish ACK loss => exact history/current
plus terminal, no effect. A restarted process never inherits a live task, even with
same executable/epoch. No historical receipt, journal, digest or file FD executes code.
No production implementation or alternate genuine-approval path is added by this PR.

Exact acceptance/read/delivery/errors/replay/CAS/lock and authenticated scope shapes
remain CP-owned section9.4; no permissive legacy write may bypass them on a supported
bound installation. Existing native unbound inputs/defaults remain unchanged. Each
actual ingress in the table above has one of the following explicit outcomes: text-only
RPC/REST/TUI/CLI/ACP uses this transaction if its whole payload is exactly supported;
Desktop drafts use typed_activity plus same acknowledged submit/control path; messaging/
rich API/native/plugin payloads remain checkpoint-ineligible and require complete
independent activity coverage or INSTALLATION capability=false. Automation never
advances human revision; if its configured input path cannot preserve canonical origin,
all-input fencing and separate queue custody, capability=false. Busy correction and
JSON-RPC response frames MUST converge on this same durable delivery adapter, not call
respond/interrupt directly under another ingress label. No accepted bytes or genuine
prompt may be dropped to obtain support. All nonterminal-U controls queue-only; no
steer/interrupt/approval enters C, even if acceptance originally said deliverable.

Actual coverage inventory which later implementation MUST close, not assumed today:

| Ingress/control | Actual seam and required handling |
| --- | --- |
| RPC/WebSocket submit | `gateway/session_controls.py:911–934`, authority `_submit`; add exact flag allowlists BEFORE digest, durable input transaction |
| Ink/classic/ACP | `ui-tui/src/app/submissionCore.ts:315,429`, `hermes_cli/gateway_agent.py:794`, `gateway_queue.py:51`, `acp_adapter/gateway_server.py:687`; submit AND busy correction/activity paths |
| Desktop drafts | `gateway/session_presence.py:117,164` is in-memory and stdio ignores activity; new acknowledged durable activity is required, no liveness timestamp substitution |
| REST chat/completions/responses | `gateway/platforms/api_server.py:1557+`, `session_api_turn.py:171–207`; rich API context not eligible simple payload; all accepted human controls/revisions covered |
| Messaging | `gateway/session_ingress.py:45`, authority `_admit_native`574/628/666, `run_busy.py:956,1032`; native envelope is not the simple family and busy actions cannot bypass inbox |
| Automated/cron/plugin/bot | `session_automation.py:530–579,648–688,717`, `session_cron.py:217`; not human revision, no inferred opt-in; full configured source coverage or capability false |
| Immediate/queued controls | `session_busy_controls.py:193–238`, `session_queued_controls.py:137–180,212`, authority `interrupt:1025–1055`; durable IDs before local effect, no steer under C |
| Approval/clarify | authority `respond:1164–1178`, `session_controls.py:1009–1039` including JSON-RPC response frames; preserve exact genuine permissions, pending prompt disqualifies pause |

## 6. Immutable manifest producer and ingestion agreement proposal

CORE new `agent/update_checkpoint/manifests.py` builds only the exact closed provider,
agent/tool-registry/launch-policy definitions in CP148 section6, outside any U/proposal,
under trusted registrar control. No arbitrary snapshot-derived manifest upload at C.
Producer reads actual resolved runtime config/backend revision, provider adapter/
endpoint/model/credential-resolver reference, exact prefix messages, enabled sanitized
tool schema AND actual handler modules/transitive imports/approval policy/effect.
ToolEntry has no immutable read_only/effect authority today; annotate/verify via
registrar-owned implementation allowlist, never infer from name or claimed tool
schema. Unknown plugin/MCP/tool middleware/native context refuses before prepare.

Provider reference binds final materialized adapter/endpoint/model; native resolver
fallback is forbidden for checkpoint/resume. Secret-free provider definition never
contains credential values. Agent max/completed iterations/cwd/policy/prefix are
exact; current defaults cannot refill absent request parameters. Runtime constructor
must use explicit manifest-bound dependencies and original SnapshotV1; no synthetic
user/update notice or prompt regeneration. CP verifies pre-existing immutable refs
under canonical guards, not a digest recomputed from the same submitted snapshot.

Ingestion is the CP-owned proposed `/manifests/{manifest_id}` ManagementEnvelope,
not a local registry or invented new CORE HTTP path. Upload order provider/tool/
launch definitions -> agent references -> installation binding revision -> loaded
attestation/capability. Read back exact refs/definitions/digests; source-only upload
is not capability. Config backend changes, plugin discovery/overrides, dependency
activation, schema/prompt/approval drift invalidate loaded eligibility and defer.
No mutable overlay may run while labeled as the old artifact. Tool lock coverage
includes requested extras recursively, .pth targets, generated adapters, native libs,
plugin dependency merges, config schema and actual bootstrap. Immutable old roots
and dependency closure stay retained for unchanged daemon's old imports and rollback.

## 7. Coordination/verification gates and remaining implementation

STATE owns physical latch/source-helper ticket; broker may emit its LocalClosureFact
only after exact STATE receipt/current generation readback AND all CP/OS helper
settlements. A typed CP closure fact does NOT supply physical write authority.
CP148 target observation/retarget and controller transfer are acceptable DIRECTIONS,
not signed consumer agreement: actual daemon owner must adopt exact private APIs,
causal_fact/arm/cancel/proposal mappings and FD staging; new exact-head reviews required.

This revision adopts ENTIRE proposed CP1489d210843 section9.1/9.2/9.3/9.4/9.5/9.6/9.7:
initial registrar and explicit healthy-registrar/no-intent broker recovery, origin-vs-
current-state settlement, positive never-begun observation/closure, original/input/
retained effect exclusion/private fetch+wrapper, physical chunking/current lineage,
ordinary barrier and category-specific persistent-original census rules. Sections5.2/
5.3 supply the CORE local journal/latch/drain mapping requested by CP. No extra CP
fields/route or tenth public broker method. Daemon exactcfa77e8 is adopted as above;
new CORE journal acknowledgement remains an explicit coordination gate, not
permission to interpret stale daemon fields permissively.
Obtain CP+daemon exact immutable acknowledgements of this revision and separate-run
independent combined HIGH-RISK exact-head review/CI before normal contract landing.
No schema/document model or consumer agreement constitutes runtime acceptance.

Required later real proofs include measured roots/FD transfer/creator-vs-sender,
changed inode/query/result/secret mismatch, every runner hop+vetter+both collector
callsites, current CP claim/start vs proposal/maintenance, all ticket/arm/Popen/Hello/
registration/gate/ACK crash cuts, delayed helper mutation after close, coordinator
transfer with debt, BOTH-role same-phase replacement, all-ingress revision/pause/apply
races and genuine approval isolation. Parent still owns real read_file AFTER pause,
original+ALL results BEFORE two-artifact swap, exactly2 isolated provider requests,
one tool/one final/silent duplicates, scheduling-disabled REAL forward replacement
mutant failing same oracle and exact restoration, original rollback, merge-SHA CI/
reexecution/full source tuple. Document/vector checks never count as those proofs.
