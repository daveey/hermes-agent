"""Settling a backlog pays one strict census and never strands queued work."""
import json
from pathlib import Path
import subprocess
import sys
import types

import pytest

ROOT = Path(__file__).resolve().parents[2]

# Real enqueue/index, settlement, background settler and cached reader on the
# hand-built ledger the pending-inventory suite uses. Only counters wrap the
# census helpers; only the ledger lock is wrapped to hold one interleaving.
SETUP = r'''
import sys, os, json, threading, time, types
from pathlib import Path
from collections import deque
sys.path.insert(0, sys.argv[1])
from hermes_cli import code_attestation as ca
from hermes_cli import code_attestation_inventory as inv
from hermes_cli import code_inventory_diagnostics as ordinary
root = Path.cwd()
MODULES, BACKLOG, case = int(sys.argv[2]), int(sys.argv[3]), sys.argv[4]
fixtures = [types.ModuleType('settlement_fixture_%d' % i) for i in range(MODULES)]
for module in fixtures:
    sys.modules[module.__name__] = module


class Lock:
    def __init__(self):
        self.inner, self.hook = threading.RLock(), None

    def acquire(self, *args, **kwargs):
        return self.inner.acquire(*args, **kwargs)

    def release(self):
        self.inner.release()
        if self.hook is not None:
            self.hook()

    def __enter__(self):
        return self.acquire()

    def __exit__(self, *_):
        self.release()

    def _is_owned(self):
        return self.inner._is_owned()


a = object.__new__(ca.Attestation)
a._lock = Lock()
a._modules = {}
ordinary.initialize_opaque_state(a)
a._generation = 0
a._unknown, a._blocking_unknowns, a._extension_unknowns = set(), set(), set()
a._components = {'core': (root, 'core', {})}
a._known, a._units = {}, []
a._tls = threading.local()
a._pending_index, a._pending = {}, deque()
a._demand = threading.Event()
a._pid = os.getpid()
a._stopping, a._settler, a._exit_hooked = True, None, True
a.defer_comparisons()
# Retained history as one completed ordinary inventory leaves it.
for name, module in list(sys.modules.items()):
    if module is not None:
        a._modules[(name, id(module))] = (module, module.__dict__.get('__file__'))
a._blobs = {}


def unit(index):
    raw = ('x = %d\n' % index).encode()
    path = root / ('pending_%d.py' % index)
    path.write_bytes(raw)
    code = compile(raw, str(path), 'exec', dont_inherit=True)
    exec(code, {})
    a._blobs[path.name] = ca._blob(raw)
    return code


codes = [unit(index) for index in range(BACKLOG)]
for code in codes:
    a._defer(code, None)
censuses, names, hits = [], [], []
real_cut, real_name = inv.diagnostic_module_cut, inv._name_preflight
def counted_cut(*args, **kw):
    censuses.append(True)
    return real_cut(*args, **kw)
def counted_name(*args):
    names.append(True)
    return real_name(*args)
inv.diagnostic_module_cut, inv._name_preflight = counted_cut, counted_name


class Opaque:
    def __getattribute__(self, key):
        hits.append(key)
        raise AttributeError(key)


class Name(str):
    def __hash__(self):
        hits.append('hash')
        return str.__hash__(self)

    def __eq__(self, other):
        hits.append('eq')
        return str.__eq__(self, other)


class Mapping(dict):
    pass


def step():
    with a._lock:
        ordinary.settle_next(a)


def refused():
    try:
        step()
    except ValueError as exc:
        return str(exc)
    raise AssertionError('changed cut admitted without a census')
'''


def _run(tmp_path, modules, backlog, case, body):
    script = tmp_path / 'probe.py'
    script.write_text(SETUP + body)
    result = subprocess.run(
        [sys.executable, '-I', '-S', str(script), str(ROOT), str(modules), str(backlog), case],
        cwd=tmp_path, text=True, capture_output=True, timeout=120, check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert not result.stderr, result.stderr
    return json.loads(result.stdout)


@pytest.mark.parametrize('reader', ['settle', 'deadline', 'background'])
def test_realistic_backlog_pays_one_census(tmp_path, reader):
    result = _run(tmp_path, 1800, 200, reader, r'''
loaded = len(sys.modules)
if case == 'background':
    # One comparison per lock hold, exactly as the daemon settler runs.
    a._stopping = False
    a._demand.set()
    a._settler = object()
    a._settle_slowly(a._pid)
    assert a._settler is None
else:
    with a._lock:
        if case == 'deadline':
            a._settle(deadline=time.monotonic() + 600)
        else:
            a._settle()
assert not a._pending and not a._pending_index
assert len(a._units) == BACKLOG and not a._unknown and a._opaque_state == 0
assert a.latched_unknowns() == ()
assert a._settlement_cut is None
print(json.dumps({'censuses': len(censuses), 'names': len(names), 'loaded': loaded}))
''')
    assert result['loaded'] > 1800
    assert result['censuses'] == 1, result
    # One census reads each name three times; a per-comparison census reads 600 times that.
    assert result['names'] <= 4 * result['loaded'], result


def test_admitted_cut_lives_only_while_comparisons_are_owed(tmp_path):
    _run(tmp_path, 8, 3, 'unchanged', r'''
assert a.__dict__.get('_settlement_cut') is None
step()
assert type(a._settlement_cut) is tuple and len(a._pending) == 2
step()
assert type(a._settlement_cut) is tuple and len(a._pending) == 1
step()
assert a._settlement_cut is None and not a._pending
assert len(censuses) == 1 and len(a._units) == 3 and not a._unknown
print(json.dumps({'censuses': len(censuses)}))
''')


@pytest.mark.parametrize('case', ['module', 'none'])
def test_appended_normal_binding_is_classified_once_without_a_census(tmp_path, case):
    _run(tmp_path, 8, 4, case, r'''
step()
before = len(names)
sys.modules['settlement_late'] = types.ModuleType('settlement_late') if case == 'module' else None
step()
assert len(censuses) == 1 and len(names) == before + 1, (len(censuses), len(names) - before)
assert a._settlement_cut[0][-1][0] == 'settlement_late'
step()
assert len(censuses) == 1 and len(names) == before + 1, (len(censuses), len(names) - before)
assert len(a._units) == 3 and not a._unknown
print(json.dumps({'censuses': len(censuses)}))
''')


@pytest.mark.parametrize('case', ['removed', 'replaced', 'forgotten', 'retained_removed'])
def test_changed_normal_cut_is_censused_again(tmp_path, case):
    _run(tmp_path, 8, 3, case, r'''
step()
if case == 'removed':
    del sys.modules[fixtures[-1].__name__]
elif case == 'replaced':
    sys.modules[fixtures[0].__name__] = types.ModuleType(fixtures[0].__name__)
elif case == 'retained_removed':
    a._modules.popitem()
else:
    a._settlement_cut = list(a._settlement_cut)
step()
assert len(censuses) == 2 and len(a._units) == 2 and not a._unknown
step()
assert len(censuses) == 2 and len(a._units) == 3
print(json.dumps({'censuses': len(censuses)}))
''')


def test_admitted_read_copies_no_binding(tmp_path):
    # A per-comparison copy of the cut is thousands of tracked containers; the
    # collections it triggers dominated the walk itself on a real process heap.
    result = _run(tmp_path, 1800, 3, 'copy', r'''
import tracemalloc
step()
helper = ordinary._inventory_helper
tracemalloc.start()
tracemalloc.reset_peak()
before = tracemalloc.get_traced_memory()[0]
admitted = ordinary._settlement_cut_current(a, helper, None)
peak = tracemalloc.get_traced_memory()[1] - before
tracemalloc.stop()
print(json.dumps({'admitted': admitted, 'peak': peak, 'loaded': len(sys.modules),
                  'censuses': len(censuses)}))
''')
    assert result['admitted'] is True and result['censuses'] == 1
    # One 56-byte pair per binding would be >100 kB here.
    assert result['loaded'] > 1800 and result['peak'] < 8192, result


@pytest.mark.parametrize('case', ['appended', 'replaced', 'retained_appended', 'retained_replaced', 'sidecar'])
def test_opaque_binding_after_admission_refuses_before_callback(tmp_path, case):
    _run(tmp_path, 8, 3, case, r'''
step()
second = a._pending[0]
payload = second[1]
opaque = Opaque()
if case == 'appended':
    sys.modules['settlement_opaque'] = opaque
elif case == 'replaced':
    sys.modules[fixtures[0].__name__] = opaque
elif case == 'retained_appended':
    a._modules[('settlement_legacy', 1)] = (opaque, None)
elif case == 'retained_replaced':
    a._modules[next(iter(a._modules))] = (opaque, None)
else:
    # Observed by a diagnostic capture, then removed: the live cut is again
    # identical to the admitted one and only retained history remembers it.
    name = fixtures[0].__name__
    sys.modules[name] = opaque
    inv.observe_opaque_bindings(a, tuple(sys.modules.items()), deadline=None)
    sys.modules[name] = fixtures[0]
    assert all(now[1] is seen[1] for now, seen in zip(sys.modules.items(), a._settlement_cut[0]))
try:
    error = refused()
finally:
    sys.modules.pop('settlement_opaque', None)
    sys.modules[fixtures[0].__name__] = fixtures[0]
assert error == 'opaque_module_unattested', error
assert hits == [], hits
assert len(a._opaque_modules) == 1 and a._unknown == {'opaque-module:1'}
assert list(a._pending)[0] is second and second[1] is payload and not second[2]
assert len(a._units) == 1
# Removing the binding cannot make the retained observation acceptable.
assert refused() == 'opaque_module_unattested'
assert hits == [] and len(a._units) == 1
print(json.dumps({'error': error}))
''')


@pytest.mark.parametrize('case', ['appended_name', 'renamed', 'mapping', 'limit',
                                  'retained_mapping', 'retained_rekeyed', 'retained_missing',
                                  'sidecar_state'])
def test_malformed_state_after_admission_poisons_before_callback(tmp_path, case):
    _run(tmp_path, 8, 3, case, r'''
step()
second = a._pending[0]
payload = second[1]
restore = None
if case == 'appended_name':
    hostile = Name('settlement_hostile')
    sys.modules[hostile] = types.ModuleType('settlement_hostile')
    restore = lambda: sys.modules.pop(hostile)
elif case == 'renamed':
    # Same position, same module object, only the key object differs.
    items = list(sys.modules.items())
    target = fixtures[0].__name__
    sys.modules.clear()
    for key, value in items:
        sys.modules[Name(key) if key == target else key] = value
    def restore():
        sys.modules.clear()
        sys.modules.update(items)
elif case == 'mapping':
    class System:
        modules = Mapping(sys.modules)
        builtin_module_names = sys.builtin_module_names
    ordinary.sys = inv.sys = System
    def restore():
        ordinary.sys = inv.sys = sys
elif case == 'limit':
    for index in range(16385 - len(sys.modules)):
        sys.modules['settlement_bulk_%d' % index] = fixtures[0]
    assert len(sys.modules) == 16385
elif case == 'retained_mapping':
    a._modules = Mapping(a._modules)
elif case == 'retained_missing':
    del a._modules
elif case == 'retained_rekeyed':
    items = list(a._modules.items())
    a._modules.clear()
    (first, identity), item = items[0]
    a._modules[(Name(first), identity)] = item
    a._modules.update(items[1:])
    assert len(a._modules) == len(items)
else:
    a._opaque_next = 5
hits.clear()
try:
    error = refused()
    observed = list(hits)
finally:
    if restore is not None:
        restore()
assert observed == [], observed
assert error in ('module_import_unavailable', 'module_metadata_unavailable',
                 'opaque_state_unavailable'), error
assert a._opaque_state == 2
assert list(a._pending)[0] is second and second[1] is payload and not second[2]
assert len(a._units) == 1
assert refused() == 'opaque_state_unavailable'
try:
    a.latched_unknowns()
    raise AssertionError('poisoned ledger served a cached read')
except ValueError as exc:
    assert str(exc) == 'opaque_state_unavailable'
print(json.dumps({'error': error}))
''')


def test_module_class_cannot_become_a_non_module_type():
    # The admitted-cut identity argument relies on this interpreter guarantee.
    class Sub(types.ModuleType):
        pass

    class Plain:
        pass

    class Other(types.ModuleType):
        pass

    for module in (types.ModuleType('plain_fixture'), Sub('sub_fixture')):
        with pytest.raises(TypeError):
            module.__class__ = Plain
        with pytest.raises(TypeError):
            module.__class__ = type('Dynamic', (), {})
        module.__class__ = Other
        assert issubclass(type(module), types.ModuleType)


RACE = r'''
a._stopping = False
held, resume, state = threading.Event(), threading.Event(), {'releases': 0}
target = 1 if case == 'refusal' else 2


def hook():
    if threading.current_thread().name != 'code-attestation-settle' or a._lock._is_owned():
        return
    if held.is_set() or (a._pending and case != 'refusal'):
        return
    state['releases'] += 1
    if state['releases'] == target:
        # 1 = released after settling the only comparison; 2 = the release in
        # which the settler observed the empty backlog and decided to exit.
        state['registered'] = a._settler
        held.set()
        resume.wait(30)


a._lock.hook = hook
a._demand.set()  # skip only the pacing delay
'''


def test_settler_exit_cannot_strand_a_comparison_queued_during_exit(tmp_path):
    result = _run(tmp_path, 8, 0, 'enqueue', RACE + r'''
first, second = unit(1), unit(2)
with a._lock:
    a._defer(first, None)
original = a._settler
assert held.wait(30), 'settler never reached its empty-backlog exit'
registered = state['registered'] is not None
with a._lock:
    a._defer(second, None)  # a module executes while the old settler is leaving
replacement = a._settler
resume.set()
original.join(30)
if replacement is not None and replacement is not original:
    replacement.join(30)
try:
    cached = list(a.latched_unknowns())
except ValueError as exc:
    cached = str(exc)
print(json.dumps({'registered_after_exit_release': registered,
                  'respawned': replacement is not None and replacement is not original,
                  'pending': len(a._pending), 'units': len(a._units), 'cached': cached,
                  'owner': a._settler is not None}))
''')
    assert result == {'registered_after_exit_release': False, 'respawned': True, 'pending': 0,
                      'units': 2, 'cached': [], 'owner': False}


def test_exiting_settler_does_not_clear_a_later_readers_demand(tmp_path):
    result = _run(tmp_path, 8, 0, 'demand', RACE + r'''
with a._lock:
    a._defer(unit(1), None)
original = a._settler
assert held.wait(30), 'settler never reached its empty-backlog exit'
assert not a._demand.is_set()  # cleared in the lock hold that observed the end
a._demand.set()  # a bounded reader asks for full speed after that observation
resume.set()
original.join(30)
print(json.dumps({'demand': a._demand.is_set(), 'owner': a._settler is not None,
                  'pending': len(a._pending)}))
''')
    assert result == {'demand': True, 'owner': False, 'pending': 0}


def test_retiring_settler_returns_without_another_iteration(tmp_path):
    result = _run(tmp_path, 8, 0, 'retire', r'''
a._stopping = False
a._demand.set()
iterations = []
clock = ordinary.perf_counter
def counted():
    iterations.append(True)
    if len(iterations) > 8:
        raise AssertionError('retired settler kept iterating')
    return clock()
ordinary.perf_counter = counted
a._settler = object()
a._settle_slowly(a._pid)
print(json.dumps({'iterations': len(iterations), 'owner': a._settler is not None,
                  'demand': a._demand.is_set()}))
''')
    assert result == {'iterations': 1, 'owner': False, 'demand': False}


def test_refused_settler_deregisters_in_the_refusing_lock_hold(tmp_path):
    result = _run(tmp_path, 8, 0, 'refusal', RACE + r'''
sys.modules['settlement_opaque'] = Opaque()
errors = []
threading.excepthook = lambda args: errors.append(args.exc_type.__name__)
try:
    with a._lock:
        a._defer(unit(1), None)
    original = a._settler
    assert held.wait(30), 'settler never released after its refusal'
    registered = state['registered'] is not None
    resume.set()
    original.join(30)
finally:
    del sys.modules['settlement_opaque']
print(json.dumps({'registered_after_refusal_release': registered, 'pending': len(a._pending),
                  'hits': hits, 'errors': errors, 'unknown': sorted(a._unknown),
                  'owner': a._settler is not None, 'demand': a._demand.is_set()}))
''')
    assert result == {'registered_after_refusal_release': False, 'pending': 1, 'hits': [],
                      'errors': [], 'unknown': ['opaque-module:1'], 'owner': False, 'demand': False}
