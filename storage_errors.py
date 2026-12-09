"""Error-classification predicates for storage failures.

A persistence contract error answers by its declared cause. Other exceptions and RPC-wrapped strings use backend-neutral diagnostic phrases; engine result-code decoding belongs to the test backend.
"""

import errno

from persistence.core.errors import PERSISTENCE_ERROR_CAUSES, CorruptStoreError, DiskFull, PersistenceError, StoreContention, StoreUnavailable

# Filesystem refusal text can survive transport wrapping without its original type.
FILESYSTEM_UNSUPPORTED_MARKERS = ("locking protocol", "not authorized", "disk i/o error")

__all__ = [
    "PERSISTENCE_ERROR_CAUSES",
    "classify_persistence_error",
    "is_disk_full_error",
    "is_lock_contention",
    "is_malformed_db_error",
]

def is_malformed_db_error(exc: BaseException) -> bool:
    """A backing store reported corruption through the persistence contract."""
    return isinstance(exc, CorruptStoreError)


def _typed_cause(exc_or_str) -> str | None:
    """The ``cause`` a contract error declares, or None when it declares none (``unknown``) or is not one."""
    if isinstance(exc_or_str, PersistenceError) and exc_or_str.cause != "unknown":
        return exc_or_str.cause
    return None


def is_lock_contention(exc_or_str) -> bool:
    """Busy right now: wait and retry. A contract error answers by type (``StoreContention``); anything else by
    its wrapped diagnostic text."""
    if isinstance(exc_or_str, StoreContention):
        return True
    if _typed_cause(exc_or_str) is not None:
        return False
    text = str(exc_or_str).lower()
    return "locked" in text or "busy" in text


# "Filesystem cannot accept another write" substrings (OSError, sqlite3, wrapped RPC strings).
_DISK_FULL_MARKERS = (
    "no space left on device", "not enough space", "database or disk is full",  # SQLITE_FULL
    "disk full", "full disk", "enospc",
)


def is_disk_full_error(exc: BaseException | str | None) -> bool:
    """Disk-full / ENOSPC: the contract's DiskFull, OSError(ENOSPC), SQLITE_FULL, or matching strings."""
    if exc is None:
        return False
    if isinstance(exc, DiskFull):
        return True
    if isinstance(exc, OSError) and getattr(exc, "errno", None) == errno.ENOSPC:
        return True
    lowered = (exc if isinstance(exc, str) else str(exc)).lower()
    return any(marker in lowered for marker in _DISK_FULL_MARKERS)


# "Database FILE structurally damaged" substrings. "database disk image is
# malformed" contains "disk", so this check MUST run before the disk bucket in
# classify_persistence_error or B-tree corruption reads as "free some disk space".
# Kept as plain substrings so sqlite3.DatabaseError, wrapped RPC strings, and logged message text all match
# the same helper. See #77386.
_DB_CORRUPTION_MARKERS = (
    "malformed", "file is not a database", "not a database", "database corruption",
)

_PERSISTENCE_CAUSE_BY_PHRASE = (
    # Aurora refusals can cross RPC as text without their typed diagnostic cause.
    (("storage_unavailable",), "store_unavailable"),
    (("turn lease",), "turn_lease"),
    (("closed by compression",), "compression_closed"),
    (("being compressed", "compression lease"), "compression"),
    # RPC-wrapped errors lose their exception type; retain the same sidecar/main-file split.
    (("deleted state.db-wal", "deleted state.db-shm"), "deleted_wal"),
    (("was replaced underneath",), "replaced"),
    (_DB_CORRUPTION_MARKERS, "corrupt"),
    (("locked", "busy"), "locked"),
    # A flush rejected by the session-row FK: the row was removed under a live agent (#123583).
    (("foreign key constraint failed",), "session_row_missing"),
)


def is_backend_unreachable(exc: object) -> bool:
    """Only proven refused/unreachable connections, never a timeout or an error's prose.

    Remote persistence wraps the socket error twice (and urllib puts it in ``reason``).
    Keep non-network store failures authoritative even when a wrapper has stale context.
    """
    pending, seen, unreachable = [exc], set(), False
    while pending:
        current = pending.pop()
        if not isinstance(current, BaseException) or id(current) in seen:
            continue
        seen.add(id(current))
        if ((_typed_cause(current) is not None and not isinstance(current, StoreUnavailable))
                or is_disk_full_error(current)
                or (isinstance(current, OSError) and current.errno is not None and current.errno not in {
                    errno.ECONNREFUSED, errno.ENETUNREACH, errno.EHOSTUNREACH, errno.ENETDOWN, errno.EHOSTDOWN})):
            return False
        if isinstance(current, OSError) and current.errno in {
                errno.ECONNREFUSED, errno.ENETUNREACH, errno.EHOSTUNREACH,
                errno.ENETDOWN, errno.EHOSTDOWN}:
            unreachable = True
        pending.extend((current.__cause__,
                        None if current.__suppress_context__ else current.__context__,
                        getattr(current, "reason", None)))
    return unreachable


def classify_persistence_error(exc_or_str) -> str:
    """Coarse cause bucket (PERSISTENCE_ERROR_CAUSES) so the user's guidance
    matches: "locked" = busy, retry; "disk" = full/read-only/permissions;
    "compression" = a live lease refused the write; "compression_closed" = adopt
    the rotated session id; "turn_lease" = fencing, not storage; "corrupt" =
    file damage (repair path, not disk space); "fts_index" = SQLite scoped the
    corruption to the FTS index (the transcript store is not damaged); "replaced" =
    main-file replacement; "deleted_wal" = a retired sidecar generation requiring
    capture inspection; "session_row_missing" = the session row was deleted under a
    live agent (FK rejection; the flush recreates it); "store_unavailable" = the
    store did not confirm the operation (a remote write may already have committed).

    A contract error that declares its cause answers with it; any other error or string is
    classified by diagnostic phrase. Corruption comes BEFORE the lock/disk buckets
    ("disk image is malformed" contains "disk")."""
    if exc_or_str is None:
        return "unknown"
    # StoreUnavailable diagnoses an unknown outcome, not necessarily an unreachable socket.
    # Retain the narrower connection proof for interactive continuation; never infer it from a timeout.
    if isinstance(exc_or_str, StoreUnavailable) and is_backend_unreachable(exc_or_str):
        return "unreachable"
    cause = _typed_cause(exc_or_str)
    if cause is not None:
        return cause
    text = str(exc_or_str).lower()
    for markers, cause in _PERSISTENCE_CAUSE_BY_PHRASE:
        if any(marker in text for marker in markers):
            return cause
    if is_disk_full_error(exc_or_str) or any(m in text for m in ("disk", "readonly", "read-only")):
        return "disk"
    return "unreachable" if is_backend_unreachable(exc_or_str) else "unknown"