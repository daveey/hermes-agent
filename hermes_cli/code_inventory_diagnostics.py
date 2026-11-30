"""Fresh module inventory preparation and bounded, payload-free scan timing.

Wall minus thread CPU does not identify GIL, filesystem or lock wait ownership.
Timing excludes lock acquisition and settlement, and includes off-lock preparation.
"""
from __future__ import annotations

import os
import sys
import threading
from itertools import islice
from pathlib import Path
from time import monotonic, monotonic_ns, thread_time_ns, perf_counter, sleep

# Never import logging from an audited inventory: its first import may execute
# stdlib generators after their provenance boundary. Gate optional timing on the
# service's already-initialized sink instead of changing the observed import graph.
logger = None
_inventory_helper = None


def initialize_opaque_state(ledger):
    # Only initial construction, never fork or recovery of an existing ledger.
    ledger._opaque_state = 0
    ledger._opaque_modules = {}
    ledger._opaque_by_name = {}
    ledger._opaque_bytes = 0
    ledger._opaque_next = 1


def check_opaque_state(self):
    # Cached readers must neither import siblings nor enumerate modules.
    state = self.__dict__.get('_opaque_state')
    if type(state) is not int or state != 0:
        raise ValueError('opaque_state_unavailable')


def module_snapshot(self):
    from hermes_cli.code_attestation import MAX_UNITS
    modules = tuple(islice(sys.modules.items(), MAX_UNITS + 1))
    if len(modules) > MAX_UNITS:
        self.mark_unknown('module-inventory-limit')
    return modules[:MAX_UNITS]


# Only cold-import edges are traversed. Missing unlisted prerequisites refuse,
# rather than guessing their transitive imports or rejecting unrelated opaque
# bindings (notably logging). This is import safety, never provenance authority.
_COLD_IMPORTS = {
    'hermes_cli.code_attestation_inventory': (
        'dataclasses', 'itertools', 'sys', 'types', 'typing',
        'hermes_cli.code_attestation_snapshot', 'hermes_cli.code_inventory_diagnostics'),
    'hermes_cli.code_attestation_snapshot': (
        '__future__', 'dataclasses', 'hashlib', 'importlib', 'json', 'time', 'types', 'typing',
        'hermes_cli.plugin_review_records', 'hermes_cli.code_provenance_disk',
        'hermes_cli.code_inventory_diagnostics'),
    'hermes_cli.plugin_review_records': ('hashlib', 'json', 're', 'pathlib'),
    'hermes_cli.code_provenance_disk': ('pathlib', 're', 'time'),
    'dataclasses': ('re', 'sys', 'copy', 'types', 'inspect', 'keyword',
                    'itertools', 'annotationlib', 'abc', 'reprlib'),
    'copy': ('types', 'weakref', 'copyreg'),
    'inspect': ('abc', 'annotationlib', 'ast', 'dis', 'collections.abc', 'enum',
                'importlib.machinery', 'itertools', 'linecache', 'os', 're',
                'sys', 'tokenize', 'token', 'types', 'functools', 'builtins',
                'keyword', 'operator', 'collections', 'weakref'),
    'annotationlib': ('ast', 'builtins', 'enum', 'keyword', 'sys', 'types'),
    'ast': ('_ast',),
    'dis': ('sys', 'types', 'collections', 'io', 'opcode', '_opcode'),
    'opcode': ('builtins', '_opcode', '_opcode_metadata'),
    '_opcode_metadata': (),
    '_opcode': (),
    '_json': (),
    '_tokenize': (),
    'copyreg': (),
    '_weakrefset': ('_weakref', 'types'),
    'weakref': ('_weakref', '_weakrefset', '_collections_abc', 'sys', 'itertools'),
    'linecache': (),
    '__future__': (),
    'token': (),
    'importlib': ('_imp', 'sys', '_frozen_importlib', '_frozen_importlib_external',
                  'importlib._bootstrap'),
    'importlib.machinery': ('importlib', 'importlib._bootstrap', 'importlib._bootstrap_external'),
    'importlib._bootstrap': ('_frozen_importlib',),
    'importlib._bootstrap_external': ('_frozen_importlib_external',),
    'tokenize': ('builtins', 'codecs', 'collections', 'functools', 'io',
                 'itertools', 're', 'sys', 'token', '_tokenize'),
    'json': ('json.decoder', 'json.encoder', 'codecs'),
    'json.decoder': ('re', 'json.scanner', '_json'),
    'json.encoder': ('re', '_json'),
    'json.scanner': ('re', '_json'),
}
# CPython's import-time stdlib closure differs across supported 3.11–3.14.
# In particular, traversing annotationlib on 3.12 invents a prerequisite that
# does not exist; omitting ast/opcode on 3.14 refuses healthy cold helpers.
# These edges protect import operands only, never certify imported code.
_LEGACY_INSPECT = ('abc', 'ast', 'dis', 'collections.abc', 'enum',
                   'importlib.machinery', 'itertools', 'linecache', 'os', 're',
                   'sys', 'tokenize', 'token', 'types', 'functools', 'builtins',
                   'keyword', 'operator', 'collections')
_LEGACY_DATACLASSES = ('re', 'sys', 'copy', 'types', 'inspect', 'keyword',
                       'functools', 'itertools', 'abc', '_thread')
_LEGACY_AST = ('sys', '_ast', 'contextlib', 'enum')
_LEGACY_DIS = ('sys', 'types', 'collections', 'io', 'opcode')
_LEGACY_LINECACHE = ('functools', 'sys', 'os', 'tokenize')
_COLD_IMPORTS.update({
    (3, 11): {
        # copy attempts this optional Jython import even on CPython. Absence
        # still raises ImportError in copy; existing operands must be checked
        # before import machinery can ask an opaque package for __path__.
        'copy': ('types', 'weakref', 'copyreg', 'org.python.core'),
        'org': (), 'org.python': (), 'org.python.core': (),
        'dataclasses': _LEGACY_DATACLASSES + ('builtins',),
        'inspect': _LEGACY_INSPECT, 'ast': _LEGACY_AST,
        'dis': _LEGACY_DIS, 'opcode': ('_opcode',),
        'linecache': _LEGACY_LINECACHE,
        'importlib': ('_imp', 'sys', '_frozen_importlib', '_frozen_importlib_external',
                      'importlib._bootstrap', 'warnings'),
        'tokenize': ('builtins', 'codecs', 'collections', 'functools', 'io',
                     'itertools', 're', 'sys', 'token'),
    },
    (3, 12): {
        'dataclasses': _LEGACY_DATACLASSES,
        'inspect': _LEGACY_INSPECT, 'ast': _LEGACY_AST + ('re',),
        'dis': _LEGACY_DIS, 'opcode': ('_opcode',),
        'linecache': _LEGACY_LINECACHE,
        'importlib': ('_imp', 'sys', '_frozen_importlib', '_frozen_importlib_external',
                      'importlib._bootstrap', 'warnings'),
    },
    (3, 13): {
        'dataclasses': ('re', 'sys', 'copy', 'types', 'inspect', 'keyword',
                        'itertools', 'abc', 'reprlib'),
        'inspect': _LEGACY_INSPECT + ('weakref',),
        'ast': _LEGACY_AST + ('re',),
        'opcode': ('_opcode', '_opcode_metadata'),
    },
}.get(sys.version_info[:2], {}))
_COLD_IMPORTS['contextlib'] = ('abc', 'os', 'sys', '_collections_abc', 'collections',
                              'functools', 'types')
_MODULE_TYPE = type(sys)
_ABSENT_IMPORT = object()


def _import_deadline(deadline):
    if deadline is not None and monotonic() >= deadline:
        raise TimeoutError('code attestation inventory budget exhausted')


def _import_namespace(namespace, limit, deadline):
    _import_deadline(deadline)
    if type(namespace) is not dict or len(namespace) > limit:
        raise ValueError('module_import_unavailable')
    entries = tuple(islice(dict.items(namespace), limit + 1))
    if len(entries) > limit:
        raise ValueError('module_import_unavailable')
    # Do not hash or compare a possibly hostile str subclass/colliding key.
    for key, _ in entries:
        _import_deadline(deadline)
        if type(key) is not str or len(key) > 240 * 1024:
            raise ValueError('module_import_unavailable')
    return dict(entries)


def _import_module_binding(modules, name, deadline):
    value = modules.get(name, _ABSENT_IMPORT)
    if value is not _ABSENT_IMPORT and type(value) is not _MODULE_TYPE:
        raise ValueError('module_import_unavailable')
    parent, _, child = name.rpartition('.')
    if parent:
        package = modules.get(parent, _ABSENT_IMPORT)
        if package is not _ABSENT_IMPORT:
            if type(package) is not _MODULE_TYPE:
                raise ValueError('module_import_unavailable')
            namespace = _import_namespace(
                _MODULE_TYPE.__dict__['__dict__'].__get__(package), 1048576, deadline)
            attribute = namespace.get(child, _ABSENT_IMPORT)
            if attribute is not _ABSENT_IMPORT and type(attribute) is not _MODULE_TYPE:
                raise ValueError('module_import_unavailable')
    return value


def preflight_inventory_import(ledger, name, *, deadline=None):
    """Refuse opaque import operands before Python can read their __spec__.

    The already-loaded observer owns this fence, so refusal imports nothing.
    It is a bounded reference cut, not atomicity against arbitrary concurrent
    sys.modules replacement, nor certification of normal module attributes.
    """
    # Serialize validation/poison with append's final settled-state store. Only
    # the import-free reference scan owns this lock; actual imports stay outside.
    lock = ledger._lock
    acquired = (lock.acquire() if deadline is None else
                lock.acquire(timeout=max(0.0, deadline - monotonic())))
    if not acquired:
        raise TimeoutError('code attestation inventory budget exhausted')
    try:
        _preflight_inventory_import_locked(ledger, name, deadline)
    finally:
        lock.release()


def _preflight_inventory_import_locked(ledger, name, deadline):
    check_opaque_state(ledger)
    try:
        modules = _import_namespace(sys.modules, 16384, deadline)
        pending, seen = [name, 'hermes_cli.code_attestation'], set()
        while pending:
            _import_deadline(deadline)
            current = pending.pop()
            if current in seen:
                continue
            seen.add(current)
            parent = current.rpartition('.')[0]
            if parent:
                pending.append(parent)
            value = _import_module_binding(modules, current, deadline)
            if value is _ABSENT_IMPORT:
                # FileLoader's retained _io.open_code calls PyFile_OpenCodeObject,
                # which resolves sys.modules['_io'].open again (3.11–3.14).
                # This edge exists for source AND bytecode reads even when
                # importlib itself is warm; source-level imports do not show it.
                # Walk it through the same exact-type fence before any import.
                pending.append('_io')
                dependencies = _COLD_IMPORTS.get(current)
                if dependencies is None:
                    if current not in sys.builtin_module_names:
                        raise ValueError('module_import_unavailable')
                else:
                    pending.extend(dependencies)
    except (ValueError, RuntimeError):
        # Existing scalar store comes before best-effort reason allocation.
        ledger._opaque_state = 2
        try:
            ledger.mark_unknown('opaque-state-unavailable')
        except Exception:  # health: allow BLE001 S110 -- scalar poison, not optional reporting, is the reader fence
            pass
        raise ValueError('module_import_unavailable') from None


def capture_snapshot(ledger, *, deadline, progress=None):
    preflight_inventory_import(ledger, 'hermes_cli.code_attestation_snapshot', deadline=deadline)
    from hermes_cli.code_attestation_snapshot import snapshot
    if progress is None:
        return snapshot(ledger, deadline=deadline)
    return snapshot(ledger, deadline=deadline, progress=progress)


def _resolve_inventory_helper(ledger, *, deadline=None):
    global _inventory_helper
    if _inventory_helper is None:
        owned = getattr(ledger._lock, '_is_owned', None)
        if not callable(owned) or owned():
            raise ValueError('module_inventory_unavailable')
        preflight_inventory_import(ledger, 'hermes_cli.code_attestation_inventory', deadline=deadline)
        from hermes_cli import code_attestation_inventory
        _inventory_helper = code_attestation_inventory
    return _inventory_helper


def _strict_cut(ledger, helper, deadline, prepared=None):
    preflight_inventory_import(ledger, 'hermes_cli.code_attestation', deadline=deadline)
    from hermes_cli.code_attestation import MAX_UNITS, _check_inventory_deadline
    cut = helper.diagnostic_module_cut(ledger, deadline=deadline)
    helper.observe_opaque_bindings(ledger, cut, deadline=deadline, strict=True)
    if prepared is not None:
        if type(prepared) is not dict:
            raise ValueError('module_inventory_unavailable')
        if len(prepared) > MAX_UNITS:
            ledger.mark_unknown('module-inventory-limit')
            raise ValueError('module_inventory_limit')
        history = []
        for key, item in dict.items(prepared):
            _check_inventory_deadline(deadline)
            if (type(key) is not tuple or len(key) != 2 or type(key[0]) is not str
                    or type(key[1]) is not int or type(item) is not tuple or len(item) != 3):
                raise ValueError('module_inventory_unavailable')
            history.append((key[0], item[0]))
        helper.observe_opaque_bindings(ledger, history, deadline=deadline, strict=True)
    return cut


def settlement_preflight(ledger, *, deadline=None):
    # A queued comparison can implicitly acquire codecs or unicodedata. Classify
    # at actual consumption, not merely at queue creation/reader preparation.
    # Never resolve a cold helper under the audit/ledger lock.
    check_opaque_state(ledger)
    helper = _inventory_helper
    if helper is None:
        raise ValueError('module_inventory_unavailable')
    if _settlement_cut_current(ledger, helper, deadline):
        return
    ledger._settlement_cut = None
    cut = _strict_cut(ledger, helper, deadline)
    history = ledger._modules
    ledger._settlement_cut = (cut, history, tuple(dict.items(history)))


def _settlement_cut_current(ledger, helper, deadline):
    """Admit a fresh reference cut the last strict census already classified.

    Every consumption still reads every live binding and every retained row.
    A read is admitted only by object identity with the censused cut plus fully
    classified appended bindings, so a backlog pays one census, not one per
    comparison. Identity is sufficient for an admitted entry: names are exact
    immutable str, and CPython refuses to reassign a module instance's class to
    a non-module type. Anything else (removal, replacement, reordering, a
    concurrent resize, changed retained history, any sidecar row) falls back to
    the strict census, which alone refuses.

    The walk reads the exact dicts in place and allocates nothing per binding:
    a private copy per comparison is thousands of tracked containers, and the
    collections it triggers cost more than the walk. Like the census cut it is
    a reference read, not atomicity against concurrent rebinding.
    """
    memo = ledger.__dict__.get('_settlement_cut')
    if type(memo) is not tuple:
        return False
    cut, history, retained = memo
    modules, live = sys.modules, ledger.__dict__.get('_modules')
    if type(modules) is not dict or live is not history:
        return False
    try:
        # A strict zip refuses a shorter or longer read without a second count.
        bindings = iter(dict.items(modules))
        for (seen_name, seen_value), (name, value) in zip(cut, islice(bindings, len(cut)), strict=True):
            if name is not seen_name or value is not seen_value:
                return False
        appended = tuple(islice(bindings, 16384 + 1 - len(cut)))
        if len(cut) + len(appended) > 16384:
            return False
        for name, value in appended:
            helper._name_preflight(name, deadline)
            if value is not None and not issubclass(type(value), _MODULE_TYPE):
                return False
        for (seen_key, seen_item), (key, item) in zip(retained, dict.items(live), strict=True):
            if key is not seen_key or item is not seen_item:
                return False
    except (RuntimeError, ValueError):
        return False
    helper._validate_opaque_state(ledger, deadline=deadline)
    if ledger._opaque_modules:
        return False
    ledger._settlement_cut = (cut + appended, history, retained)
    return True


def latched_unknowns(self):
    """Cached readers never run comparisons, imports or a module census."""
    with self._lock:
        self._check_opaque_state()
        if self.__dict__.get('_pending'):
            raise ValueError('pending_comparisons_unavailable')
        return tuple(sorted(self._unknown))


def settle_next(ledger, *, deadline=None):
    entry = ledger._pending[0]
    try:
        ledger._settle_entry(entry, deadline=deadline)
    finally:
        # A preflight refusal retains payload and queue custody. An interrupted
        # real comparison is settled/unknown. Recursive readers may drain it.
        if entry[2] and ledger._pending and ledger._pending[0] is entry:
            ledger._pending.popleft()
        if not ledger._pending:
            # The admitted cut is retained only while comparisons are owed.
            ledger._settlement_cut = None


def settle_slowly(ledger, pid, *, delay, duty):
    # One comparison per lock hold; refusal leaves the backlog owed without a
    # busy retry loop or an exception payload emitted by the daemon thread.
    demand = ledger._demand
    demand.wait(delay)
    while True:
        began = perf_counter()
        with ledger._lock:
            retire = True
            try:
                if (os.getpid() == pid and ledger._pid == pid
                        and ledger._pending and not ledger._stopping):
                    settle_next(ledger)
                    retire = False
            except Exception:  # health: allow BLE001 S110 -- preflight refusal retains work; no private daemon exception payload
                pass
            finally:
                if retire:
                    # Deregister in the lock hold that observed the end of
                    # this settler's work. An enqueue after this release must
                    # see no owner and start one; a reader's later demand is
                    # never cleared by an exiting settler.
                    ledger._settler = None
                    demand.clear()
            if retire:
                return
        if not demand.is_set():
            sleep(max(0.001, (perf_counter() - began) * (1 / duty - 1)))


def classify_module_file(self, name, filename, path, owner):
    if owner is not None or path is None or not self._trusted_stdlib_path(path):
        if owner is None and path is not None and self._dependency_module_path(name, path):
            return
        if not str(filename).endswith(".py"):
            self.mark_unknown("non-source-module:" + name)
        elif owner is None:
            self._extension_unknown("unrooted-module:" + name, filename)


class InventoryDiagnostics:
    def __init__(self):
        global logger
        self.stages = {name: [0, 0, 0] for name in ('resolve', 'owner', 'classify')}
        self.count = 0
        self.enabled = False
        self.sink = logger
        acquired = False
        setup_lock = None
        try:
            existing = sys.modules.get('logging')
            setup_lock = getattr(existing, '_lock', None)
            # getLogger and an isEnabledFor cache miss both take this RLock.
            # Optional observation must not queue behind logging configuration;
            # declining timing never skips the underlying attestation inventory.
            if setup_lock is not None:
                acquired = setup_lock.acquire(blocking=False)
                if not acquired:
                    return
            if self.sink is None:
                getter = getattr(existing, 'getLogger', None)
                self.sink = getter(__name__) if callable(getter) else None
                logger = self.sink
            self.enabled = self.sink is not None and self.sink.isEnabledFor(20)
            self.begin = (monotonic_ns(), thread_time_ns()) if self.enabled else None
        except Exception:  # health: allow BLE001 -- optional observer failures must not replace an inventory result
            self.enabled = False
        finally:
            if acquired and setup_lock is not None:
                setup_lock.release()

    def call(self, stage, function, *args):
        begin = None
        if self.enabled:
            try:
                begin = monotonic_ns(), thread_time_ns()
            except Exception:  # health: allow BLE001 -- a failed clock disables diagnostics, not the observed operation
                self.enabled = False
        try:
            return function(*args)
        finally:
            if begin is not None and self.enabled:
                try:
                    row = self.stages[stage]
                    row[0] += 1
                    row[1] += monotonic_ns() - begin[0]
                    row[2] += thread_time_ns() - begin[1]
                except Exception:  # health: allow BLE001 -- preserve the operation's exact exception/result
                    self.enabled = False

    def stop(self, completed):
        self.outcome = 'completed' if completed else 'aborted'
        self.total = None
        if self.enabled:
            try:
                preparation = getattr(self, 'preparation_total', (0, 0))
                if hasattr(self, 'preparation_total') and not getattr(self, 'classifying', False):
                    # Preparation finished, but classification never began.
                    # Reacquire/settlement time is not inventory scan time.
                    self.total = preparation
                    return
                self.total = (monotonic_ns() - self.begin[0] + preparation[0],
                              thread_time_ns() - self.begin[1] + preparation[1])
            except Exception:  # health: allow BLE001 -- optional clocks cannot replace inventory failure
                self.enabled = False

    def finish(self):
        if not self.enabled:
            return
        try:
            total = getattr(self, 'total', None)
            if total is None:
                total = monotonic_ns() - self.begin[0], thread_time_ns() - self.begin[1]
            stages = {key: (row[0], row[1] / 1_000_000, row[2] / 1_000_000)
                      for key, row in self.stages.items()}
            stages['modules'] = (self.count,
                max(0, total[0] - sum(r[1] for r in self.stages.values())) / 1_000_000,
                max(0, total[1] - sum(r[2] for r in self.stages.values())) / 1_000_000)
            self.sink.info('code_inventory pid=%d thread=%d request_ns=%d modules=%d '
                        'wall_ms=%.3f cpu_ms=%.3f outcome=%s stages=%s', os.getpid(),
                        threading.get_ident(), self.begin[0], self.count,
                        total[0] / 1_000_000, total[1] / 1_000_000,
                        getattr(self, 'outcome', 'completed'), stages)
        except Exception:  # health: allow BLE001 S110 -- an optional sink/clock failure must never replace an inventory result; no recursive logging
            pass


def inventory_modules(ledger, *, deadline=None, diagnostics=None, prepared=None):
    # Resolve audited code before taking the same lock used by public readers.
    helper = _resolve_inventory_helper(ledger, deadline=deadline)
    with InventoryObservation(ledger, deadline=deadline, enabled=False):
        return _inventory_modules_locked(ledger, helper, deadline=deadline,
                                         diagnostics=diagnostics, prepared=prepared)


def _inventory_modules_locked(ledger, helper, *, deadline=None, diagnostics=None, prepared=None):
    cut = _strict_cut(ledger, helper, deadline, prepared)
    from hermes_cli.code_attestation import MAX_UNITS, _check_inventory_deadline

    if diagnostics is not None:
        diagnostics.scanned = True
        diagnostics.classifying = True
        diagnostics.count = 0
        if diagnostics.enabled:
            try:
                diagnostics.begin = monotonic_ns(), thread_time_ns()
            except Exception:  # health: allow BLE001 -- timing failure cannot stop the inventory
                diagnostics.enabled = False
    completed = False
    try:
        # Retain the initial observations too: a removed/replaced module or an
        # overwritten filename must not erase evidence seen during preparation.
        entries = [(name, item[0], item[1], item) for (name, _), item in (prepared or {}).items()]
        for name, module in cut:
            filename = getattr(module, '__file__', None)
            item = prepared.get((name, id(module))) if prepared is not None else None
            if item is None or item[0] is not module or item[1] != filename:
                entries.append((name, module, filename, None))
        for name, module, filename, item in entries:
            _check_inventory_deadline(deadline)
            if diagnostics is not None:
                diagnostics.count += 1
            if item is not None:
                if filename:
                    ledger._resolved_module_file(name, filename, item[2], diagnostics=diagnostics)
            else:
                # New/replaced modules and changed filenames never reuse a result.
                ledger._module_file(name, filename, diagnostics=diagnostics)
            key = (name, id(module))
            identity = (module, filename)
            if ledger._modules.get(key) == identity:
                continue
            if len(ledger._modules) >= MAX_UNITS:
                ledger.mark_unknown('module-inventory-limit')
                continue
            ledger._modules[key] = identity
            ledger._generation += 1
        completed = True
    finally:
        if diagnostics is not None:
            diagnostics.stop(completed)


class InventoryObservation:
    """Only the outer ledger reader may look up or emit to a logging sink.

    Nested/private inventories remain fully verified but uninstrumented. Timing
    starts inside the scan and stops before release; logging runs only off-lock.
    """
    def __init__(self, ledger, *, deadline=None, enabled=True, prepare=False):
        self.ledger = ledger
        self.lock = ledger._lock
        self.deadline = deadline
        owned = getattr(self.lock, '_is_owned', None)
        outer = callable(owned) and not owned()
        self.diagnostics = None
        self.prepare = prepare and outer
        self.prepared = None
        if enabled and outer:
            _resolve_inventory_helper(ledger, deadline=deadline)

    def __enter__(self):
        try:
            if self.prepare:
                self._prepare()
            self._acquire()
        except BaseException:
            if self.diagnostics is not None and getattr(self.diagnostics, 'scanned', False):
                self.diagnostics.stop(False)
                self.diagnostics.finish()
            raise
        return self.diagnostics

    def _acquire(self):
        # Use the clock retained before ledger activation. Reimporting time here
        # can dispatch opaque module callbacks before either fresh or cached guards.
        acquired = (self.lock.acquire() if self.deadline is None else
                    self.lock.acquire(timeout=max(0.0, self.deadline - monotonic())))
        if not acquired:
            raise TimeoutError('code attestation inventory budget exhausted')

    def _prepare(self):
        helper = _resolve_inventory_helper(self.ledger, deadline=self.deadline)
        preflight_inventory_import(self.ledger, 'hermes_cli.code_attestation', deadline=self.deadline)
        from hermes_cli.code_attestation import _check_inventory_deadline

        # Only collect module identities under the ledger lock. Filesystem work
        # is fresh on EVERY call, never cached across observations or retries.
        self._acquire()
        try:
            if self.deadline is None:
                self.ledger._settle()
            else:
                self.ledger._settle(deadline=self.deadline)
            _check_inventory_deadline(self.deadline)
        except BaseException:
            self.lock.release()
            raise
        timer = self.diagnostics
        begin = None
        if timer is not None and timer.enabled:
            try:
                begin = monotonic_ns(), thread_time_ns()
                timer.begin = begin
                timer.scanned = True
            except Exception:  # health: allow BLE001 -- optional clocks cannot alter verification
                timer.enabled = False
        try:
            cut = _strict_cut(self.ledger, helper, self.deadline)
            snapshot = tuple((name, module, getattr(module, '__file__', None))
                             for name, module in cut)
        finally:
            self.lock.release()
        prepared = {}
        for name, module, filename in snapshot:
            _check_inventory_deadline(self.deadline)
            if timer is not None:
                timer.count += 1
            path = None
            if filename and not filename.startswith('<'):
                path = (timer.call('resolve', Path(filename).resolve) if timer is not None
                        else Path(filename).resolve())
            prepared[(name, id(module))] = (module, filename, path)
        _check_inventory_deadline(self.deadline)
        self.prepared = prepared
        if begin is not None and timer is not None and timer.enabled:
            try:
                timer.preparation_total = monotonic_ns() - begin[0], thread_time_ns() - begin[1]
            except Exception:  # health: allow BLE001 -- optional clocks cannot alter verification
                timer.enabled = False

    def __exit__(self, _kind, _value, _traceback):
        self.lock.release()
        if self.diagnostics is not None and getattr(self.diagnostics, 'scanned', False):
            if _kind is not None and not hasattr(self.diagnostics, 'total'):
                self.diagnostics.stop(False)
            self.diagnostics.finish()
