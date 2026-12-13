# SQLite retirement boundary

Required invariant: production acquires no SQLite engine, including external
file conveniences; retained API request identities never become duplicate work.
Only explicit unit or offline migration paths may carry an engine.

Retired cron, projects and shared-metrics stores select Aurora from a configured
CP URL without PRIMARY/SESSIONS opt-in. Explicit subsystem false declarations
still opt out; missing credentials/receipts and pytest live-Aurora guards remain
refusals, not SQLite fallbacks. PRIMARY/SESSIONS retain the separate session
backend boundary. Watcher and migration fixtures must use subsystem opt-outs
instead of assuming PRIMARY=0 disables these stores.

Retire external SQLite conveniences explicitly rather than hiding runtime
imports behind an allowlist or a migration-named runtime module. Keep old
contract oracles opt-in and test production refusal independently.

Preserve nullable legacy model semantics during API identity migration: the
first fallback must be persisted with the document CAS, not returned as null or
reselected on a later route. Unknown write ACKs escape without replay.

Evidence on b54074ffac: strict engine guard passed; canonical 13-file run had
199 passed, 0 failed, 2 native-platform skips; scripts/check passed 24 checks.
Independent review requested model fallback repair (subsequently implemented).
Broad CI remains unqualified; no review approval, merge or deployment is claimed.

Historical gateway/ACP/Telegram behavior tests must name the pytest gateway
oracle explicitly. A parent pytest process does not grant its ordinary Python
child the unit-test backend. The production missing-enrollment control remains
on the untouched gateway entrypoint. Imported composite fixtures must install
their own cron/metrics oracles; importing a fixture does not import its sibling
fixtures into every consumer's namespace.

Independent exact-head review of 42aa5af9c1 requested changes: the API source
refusal checked only the main pathname, and the Nix probe narrowed configured
readiness coverage. The candidate follow-up checks main/-wal/-shm/-journal with
lstat and fails closed on an uninspectable member before publication; seven new
whole-public-document cases failed on the old code and pass with the repair.
The Nix coverage narrowing is reverted: the original live-readiness requirement
remains. Its empty-home harness still needs actual Aurora enrollment/CP setup;
this unresolved CI failure is not waived or presented as a successful check.

The explicit pytest module oracle suppresses only pytest's terminal reporter,
not assertions or exit status, so historical ACP JSONL peers retain clean stdout.
Its standalone child controls prove an active test backend, exact argument
forwarding and nonzero exit preservation. Ordinary production entrypoints remain
Aurora-only. Source gates and partial suites are not whole-CI acceptance.

ACP catalogue tests test_gateway_controls.py and test_gateway_catalog_cwd.py now
use the native loopback Aurora store rather than the SQLite inventory. The shared
shell peer must synchronize original-record message history into its typed wire
before append, preserving global row IDs and total message counts. A cold review
found this divergence when typed state was recreated over existing history; the
regression exercises that transition. Initial CI also hit the known gateway
profile-management ticket KeyError; it remains a real failure, not a waiver.
Both SQLite fixture trees and the remaining inventory still require migration.
