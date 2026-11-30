# Derived attestation cache

The cache speeds comparisons; it is **not an allowlist**. All routes still
install executed-code attestation. Core source must still match its boot-pinned
Git blob, dependency bytes must still match their current RECORD receipt, and
executed code must match the cached compiler digest. No route is exempted.
Misses, unsupported platforms, malformed entries and untrusted filesystem paths
use the original compiler/parser. RECORD remains installer trust, not audit
coverage. Fresh RECORD bytes are hashed even on a parsing-cache hit.

## Trust and format

`/var/cache/hermes-attestation/v1` contains JSON, never executable bytecode or
pickle. Only root publishes. Readers open each ancestor from `/` with directory
fds and `O_NOFOLLOW`, checking root ownership and absence of group/other write
permission. They check the opened regular file, link count and bounded length.
A root-owned file below a user-writable parent is **not** trusted.

Compiler keys include format version, Git-style blob ID **and** SHA-256 of
fresh source, exact compiler filename, optimization, full Python version,
implementation/cache tag and explicit compile flags. Code digests recursively
include all code fields (including nested filenames, constants, line and
exception tables). The v3 digest normalizes the finite compiler constant types,
then encodes the copied CodeType tree with native marshal version two and hashes
it once. No copied code or marshal data is loaded or executed. Version two has
no reference/intern table and preserves float/complex bits; the full interpreter
build is pinned in the key. Literal tuples, frozensets and Python 3.14 slices
have disjoint tags, and frozenset members are sorted by their encoded bytes.
Mutable buffers and unsupported constants are rejected, never marshalled as bytes.
Compiler keys carry `digest-v3:marshal-v2`, so older digests safely miss until the
reviewed publisher is updated and a privileged prewarm fills the new keys.
RECORD keys contain the SHA-256 of the original bytes and parser format version;
accepted duplicate rows survive so ambiguous ownership remains rejected.

Generator-origin checks of nested stdlib code (namedtuple/dataclass callers) also accept a positive
match against the nested digests in the protected entry for the same fresh source and exact filename;
any miss or negative answer recompiles as before. No format change: existing entries serve it.

## Privileged post-deploy prewarm

This is an administrator/deployment operation, never a privilege request during
ordinary CLI startup. First land the reviewed code and allow the normal core
update. Then install the reviewed `hermes_cli/code_attestation_cache.py` as
root-owned `/usr/local/libexec/hermes-attestation-cache.py` (0644). Use a
**root-owned, non-user-writable Python distribution**, including its stdlib and
all parent directories, with the same full version/build as the Hermes runtime.
Do not elevate the user-writable managed interpreter or import the checkout as
root. A separately verified vendor distribution installed under `/opt` is an
appropriate publisher runtime. The publisher imports only its trusted stdlib,
and compiles source as data; it never imports or executes deployed modules.

Run with an isolated environment and finite resource/time limits, after each
core or dependency deploy (substitute the actual canonical paths):

```
sudo /usr/bin/timeout 900 /opt/hermes-attestation/python/bin/python3 -I \
  /usr/local/libexec/hermes-attestation-cache.py /path/to/deployed/core \
  --site /path/to/managed/python/lib/python3.14 \
  --site /path/to/managed/environment/lib/python3.14/site-packages
```

The `--site` paths are the **original runtime locations**, not the publisher's
stdlib: exact filenames participate in the key. Include every committed managed
site-packages root used by bootstrap. The prewarm emits a JSON compiled-entry
count. Root-owned JSON is atomically published with fsync; a killed prewarm
leaves existing entries valid and misses safe. A later prewarm can fill them.
All three optimization levels are generated. Hidden, venv, node_modules and
pycache directories are excluded from recursive source discovery; pass an
excluded environment as an explicit `--site` argument.

Deployment does not require a prewarm for correctness. The cache has no TTL:
content/interpreter/filename changes miss automatically. Delete entries as root
to reclaim space or roll back the optimization. Never chown the cache to the
runtime user. Unprivileged processes never populate or refresh it.

## Kanban integrity schedule

Cold connects reuse a scanned snapshot only if the main database, WAL and
rollback journal all have exactly the same device, inode, size, mtime_ns and
ctime_ns (including sidecar absence). No file is opened for these stat probes,
so they cannot drop SQLite's POSIX locks. mtime restoration alone cannot conceal
a same-inode write because ctime changes. A verdict is published only if these
stamps are identical before and after the SQLite scan; concurrent writes
withhold unchanged-snapshot reuse. Any changed or unreadable stamp falls back
to a scan. With no recent full-check verdict, connects run `integrity_check`
as before; otherwise they run `quick_check(1)`. The hint is
`<db>.integrity-v1.json`, separate from
the retired hot-patch marker. It binds the device/inode and full-check **start**
time; a read never extends the ten-minute deadline. Replaced files, expired or
future timestamps, malformed or writable markers and stranded WAL views miss.
Quick checks may refresh the snapshot stamp but never the full-check deadline.
Concurrent cold misses may do redundant full checks, not delay each other behind
the schema lock. A changed file identity during a probe cannot publish a verdict.

`quick_check` does not check index/table correspondence or UNIQUE consistency:
index-only corruption is checked on the next full probe (at most ten minutes of
cold-connect traffic), not represented as freshly checked on every connect.
Structural damage in changed generations is still checked immediately,
including corruption rewritten in-place under the same inode with restored
mtime. The marker is a same-user scheduling hint, not a security trust root;
it does not protect a database from its own writer deliberately forging the
marker. It cannot make changed generation stamps match an older snapshot.
Suspicions
still take the original locked full-check, independent-process confirmation,
backup-before-REINDEX and quarantine paths. Transient SQLite I/O/locking errors
are not called corruption. Already-initialized same-process connections retain
their existing behavior.

For rollout, record ten separate `hermes kanban show ID --json` runtimes and the
median; separately record `code_attestation.route_report()` under the supported
managed-stub bootstrap. Confirm no diff in the retired bootstrap/DB hot-patch
files, without modifying unrelated live edits.
