"""Bounded retained execution observations, never inventory or provenance closure.

No ledger readers (they settle comparisons and scan disk), imports, path operations,
encoding or hashing under its lock. Copy only a fixed number of fixed scalar fields;
unknown text, source, tokens, configuration and arbitrary receipt keys stay private.
Path hashes use UTF-8/surrogatepass of the retained spelling, not content identity.
"""
import hashlib
from itertools import islice
import os
import sys
import threading
import uuid
from hermes_cli import selection_observations, startup_observations

_identity = None
_identity_lock = threading.Lock()
MAX_ROWS = 256  # per retained section; no pagination/inventory implied
MAX_TEXT = 4096
ROW_KEYS = ("filename", "path", "source_sha256", "sha256", "git_blob", "generation",
            "producer_sha256", "interpreter_sha256", "kind")
KINDS = frozenset({"source", "native", "generated", "pth", "pth-exec", "prehook-module",
                   "trusted_bootstrap_seed", "relaunch_prefix_stdlib", "trusted_launcher_script"})
ROUTES = frozenset({"managed-stub", "console-main-first", "managed-stub-relaunch", "managed-worker-stub"})
SESSION_READ_PATHS = frozenset({
    "/api/sessions", "/api/profiles/sessions", "/api/profiles/sessions/stamps",
    "/api/profiles/sessions/sidebar",
})


def _after_fork():
    global _identity, _identity_lock
    _identity, _identity_lock = None, threading.Lock()


if hasattr(os, "register_at_fork"):
    os.register_at_fork(after_in_child=_after_fork)


def process_identity():
    global _identity
    with _identity_lock:
        pid = os.getpid()
        if _identity is None or _identity["pid"] != pid:
            _identity = {"pid": pid, "boot_id": uuid.uuid4().hex}
        return dict(_identity)


def _scalars(row, keys):
    # Fixed-key lookup, never dict(row) or iteration over unknown keys/values.
    result = {}
    for key in keys:
        value = row.get(key)
        if ((key == "generation" and type(value) is int and 0 <= value < 2**63)
                or (key != "generation" and type(value) is str and len(value) <= MAX_TEXT)):
            result[key] = value
        elif value is not None:
            result["withheld_field_count"] = result.get("withheld_field_count", 0) + 1
    return result


def _digest(value, length=64):
    return (value if type(value) is str and len(value) == length
            and all(c in "0123456789abcdef" for c in value) else None)


def _path_hash(value):
    return hashlib.sha256(value.encode("utf-8", "surrogatepass")).hexdigest()


_PATH_KEYS = frozenset({"filename", "path", "executable", "prefix", "base_prefix"})
_PROJECTORS = {
    **dict.fromkeys(_PATH_KEYS, _path_hash),
    "generation": lambda value: value,
    "withheld_field_count": lambda value: value,
    "kind": lambda value: value if value in KINDS else "withheld",
    "route": lambda value: value if value in ROUTES else None,
    "git_blob": lambda value: _digest(value, 40),
    "boot_sha": lambda value: _digest(value, 40),
}


def _project(row):
    return {(key + "_sha256" if key in _PATH_KEYS else key):
            _PROJECTORS.get(key, _digest)(value) for key, value in row.items()}


def _section(total, rows):
    return {"total": total, "included": len(rows), "truncated": total > len(rows),
            "entries": [_project(row) for row in rows]}


def ledger_metadata():
    module = sys.modules.get("hermes_cli.code_attestation")
    ledger = getattr(module, "_installed", None)
    result = {"state": "unavailable", "reason": "not_installed",
              "full_provenance": False, "unknown_count": None,
              "unknown_details": "withheld", "pending_count": None,
              "inventory_performed": False, "comparisons_settled": False}
    if ledger is None:
        return result
    if ledger._pid != os.getpid():
        return {**result, "reason": "inherited_ledger"}
    if not ledger._lock.acquire(blocking=False):
        return {**result, "reason": "ledger_busy"}
    try:
        # Attestation uses an RLock and its audit hook can acquire it. These fixed
        # primitive reads do not emit compile/exec/import/ctypes audit events.
        result.update(state="observed", reason=None, refused=ledger._refused,
                      generation=ledger._generation, unknown_count=len(ledger._unknown),
                      pending_count=len(ledger._pending))
        sections = []
        for name, rows in (("executed_units", ledger._units),
                           ("dependency_units", ledger._dep_units.values()),
                           ("bootstrap_seeds", ledger._seed)):
            sections.append((name, len(rows), [_scalars(row, ROW_KEYS)
                                              for row in islice(rows, MAX_ROWS)]))
        boot = _scalars(vars(ledger), ("boot_sha", "route", "stub_head_digest"))
        interpreter = _scalars(ledger.interpreter_identity,
                               ("executable", "prefix", "base_prefix", "binary_sha256"))
    finally:
        ledger._lock.release()
    result["boot"] = _project(boot)
    result["interpreter"] = _project(interpreter)
    for name, total, rows in sections:
        result[name] = _section(total, rows)
    return result


def runtime_evidence():
    module = sys.modules.get("pm.activation_receipt")
    activation = (module.observation() if module is not None else
                  {"state": "unknown", "completed": False})
    return {"schema_version": 1, "process": process_identity(),
            "activation": activation, "ledger": ledger_metadata(),
            "startup": startup_observations.snapshot(),
            "selection": selection_observations.snapshot(), "full_provenance": False}


async def session_boot_middleware(request, call_next):
    # Registered inside auth; also exclude downstream authentication failures.
    response = await call_next(request)
    if (request.method == "GET" and request.url.path in SESSION_READ_PATHS
            and response.status_code not in (401, 403)):
        identity = process_identity()
        response.headers["X-Hermes-Boot-Id"] = identity["boot_id"]
        response.headers["X-Hermes-Process-Id"] = str(identity["pid"])
    return response


async def get_runtime_evidence():
    from fastapi.responses import JSONResponse
    return JSONResponse(runtime_evidence(), headers={"Cache-Control": "no-store"})
