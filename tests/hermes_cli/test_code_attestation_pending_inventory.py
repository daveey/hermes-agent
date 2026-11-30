"""Pending byte comparisons must not acquire opaque compiler prerequisites."""
import json
from pathlib import Path
import subprocess
import sys

import pytest

ROOT = Path(__file__).resolve().parents[2]

# Consumer regressions use real enqueue/index, byte compilation and readers.
# Isolated children leave codec and Unicode-name registry lookups naturally cold;
# later recursion/pacing seam tests explicitly instrument their interleavings.
SETUP = r'''
import sys, os, json, threading, time
from pathlib import Path
from collections import deque
sys.path.insert(0, sys.argv[1])
from hermes_cli import code_attestation as ca
from hermes_cli import code_attestation_inventory as inv
from hermes_cli import code_inventory_diagnostics as ordinary
root = Path.cwd()
a = object.__new__(ca.Attestation)
a._lock = threading.RLock()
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
a._stopping, a._settler = True, None
a.defer_comparisons()
operand, mode = sys.argv[2:4]
if operand == 'codec':
    name = 'encodings.cp1252'
    source = '# coding: cp1252\nx = "café"\n'
    raw = source.encode('latin-1')
    assert name not in sys.modules
    import encodings.cp1252 as original
    executed_source = source
elif operand == 'multibyte':
    name = 'encodings.shift_jis'
    source = '# coding: shift_jis\nx = "日本"\n'
    raw = source.encode('shift_jis')
    original = sys.modules[name]
    executed_source = source
elif operand == 'custom':
    import codecs as original
    name = 'codecs'
    source = '# coding: pending_probe_codec\nx = "café"\n'
    raw = source.encode('latin-1')
    executed_source = source
    def search_codec(encoding):
        if encoding == 'pending_probe_codec':
            return original.CodecInfo(name=encoding, encode=original.latin_1_encode,
                                      decode=original.latin_1_decode)
    original.register(search_codec)
else:
    name = 'unicodedata'
    source = "x = '\\N{LATIN SMALL LETTER A}'\n"
    raw = source.encode('ascii')
    executed_source = "x = 'a'\n"
    assert name not in sys.modules
    import unicodedata as original
path = root / 'pending_source.py'
path.write_bytes(raw)
if operand == 'unicode':
    # Compile in another interpreter: retain exact line/column metadata without
    # priming this process's Unicode-name C API before the comparison.
    import subprocess, marshal
    compiled = subprocess.run([sys.executable, '-I', '-S', '-c',
        "import marshal,sys;sys.stdout.buffer.write(marshal.dumps(compile(sys.stdin.buffer.read(),sys.argv[1],'exec',dont_inherit=True)))",
        str(path)], input=raw, capture_output=True, timeout=10, check=True)
    code = marshal.loads(compiled.stdout)
else:
    code = compile(executed_source, str(path), 'exec', dont_inherit=True)
exec(code, {})
a._blobs = {'pending_source.py': ca._blob(raw)}
a._defer(code, None)
entry = a._pending[0]
payload = entry[1]
assert a._pending_index[id(code)] is entry
hits = []
class Opaque:
    def __getattribute__(self, key):
        hits.append(key)
        return getattr(original, key)
preexisting = {k for k, v in sys.modules.items()
               if v is not None and not issubclass(type(v), type(sys))}
'''

READ = r'''
def consume():
    if mode == 'strict':
        return a.unknowns()
    if mode == 'cached':
        return a.latched_unknowns()
    if mode == 'partition':
        return a.quiet_unknown_partition(inventory=False)
    with a._lock:
        if mode == 'entry':
            return a._settle_entry(entry)
        if mode == 'code':
            return a._settle_code(code)
        if mode == 'under':
            return a._settle_under(root)
        if mode == 'own':
            return a._own(code, ['module', (code, None), False, None, None])
        return a._settle()
'''


def _run(tmp_path, operand, mode, body):
    script = tmp_path / 'probe.py'
    script.write_text(SETUP + READ + body)
    result = subprocess.run(
        [sys.executable, '-I', '-S', str(script), str(ROOT), operand, mode],
        cwd=tmp_path, text=True, capture_output=True, timeout=30, check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert not result.stderr, result.stderr
    return json.loads(result.stdout)


@pytest.mark.parametrize('operand', ['codec', 'unicode'])
@pytest.mark.parametrize('mode', ['strict', 'cached', 'partition', 'entry', 'code', 'under', 'own', 'settle'])
def test_pending_consumers_refuse_before_callback_and_retain_work(tmp_path, operand, mode):
    result = _run(tmp_path, operand, mode, r'''
sys.modules[name] = Opaque()
try:
    try:
        consume()
        error = None
    except ValueError as exc:
        error = str(exc)
finally:
    sys.modules[name] = original
assert hits == [], hits
assert error is not None
assert len(a._pending) == 1 and a._pending[0] is entry
assert entry[1] is payload and entry[2] is False
assert a._pending_index[id(code)] is entry
if mode in ('cached', 'partition'):
    assert error == 'pending_comparisons_unavailable', error
    assert not a._opaque_modules and not a._unknown and a._opaque_state == 0
    # Refusing a cached read is not poisoning a healthy pending comparison.
    with a._lock:
        a._settle()
    assert not a._pending and len(a._units) == 1
    assert a.latched_unknowns() == ()
else:
    assert error == 'opaque_module_unattested', error
    assert {row[2] for row in a._opaque_modules.values()} == preexisting | {name}
    assert a._unknown == {f'opaque-module:{n}' for n in a._opaque_modules}
    # Removing the live binding cannot make retained history acceptable.
    try:
        with a._lock:
            a._settle()
        raise AssertionError('removed opaque history accepted')
    except ValueError as exc:
        assert str(exc) == 'opaque_module_unattested'
print(json.dumps({'hits': hits, 'error': error}))
''')
    assert result['hits'] == []


@pytest.mark.parametrize('operand', ['codec', 'unicode', 'multibyte', 'custom'])
def test_healthy_pending_encoded_comparison_preserves_receipts(tmp_path, operand):
    _run(tmp_path, operand, 'settle', r'''
consume()
assert not hits and not a._pending and not a._pending_index
assert not a._unknown and a._opaque_state == 0
assert len(a._units) == 1
assert a._units[0]['source_sha256'] == ca._sha(raw)
assert a._known[id(code)][0] is code
assert a.latched_unknowns() == ()
print(json.dumps({'units': len(a._units)}))
''')


@pytest.mark.parametrize('operand', ['codec', 'unicode'])
def test_background_refusal_relinquishes_owner_without_consuming(tmp_path, operand):
    _run(tmp_path, operand, 'settle', r'''
sys.modules[name] = Opaque()
a._stopping = False
a._demand.set()
errors = []
threading.excepthook = lambda args: errors.append(args.exc_type.__name__)
worker = threading.Thread(target=a._settle_slowly, args=(a._pid,))
a._settler = worker
worker.start()
worker.join(10)
assert not worker.is_alive(), 'settler kept retrying refused comparison'
sys.modules[name] = original
assert not hits and not errors, (hits, errors)
assert a._settler is None and not a._demand.is_set()
assert list(a._pending) == [entry] and entry[1] is payload and not entry[2]
assert a._pending_index[id(code)] is entry
assert {row[2] for row in a._opaque_modules.values()} == preexisting | {name}
print(json.dumps({'owner': a._settler}))
''')


def test_missing_helper_under_lock_preserves_obligation_without_import(tmp_path):
    _run(tmp_path, 'codec', 'entry', r'''
ordinary._inventory_helper = None
imports = []
def audit(event, args):
    if event == 'import':
        imports.append(args[0])
sys.addaudithook(audit)
try:
    consume()
    raise AssertionError('missing helper accepted')
except ValueError as exc:
    assert str(exc) == 'module_inventory_unavailable'
assert not imports and ordinary._inventory_helper is None
assert list(a._pending) == [entry] and entry[1] is payload and not entry[2]
assert a._pending_index[id(code)] is entry and a._opaque_state == 0
ordinary._resolve_inventory_helper(a)
with a._lock:
    a._settle()
assert not a._pending and len(a._units) == 1
print(json.dumps({'imports': imports}))
''')


@pytest.mark.parametrize('mode', ['cached', 'partition'])
def test_cached_pending_never_imports_enumerates_or_compiles(tmp_path, mode):
    _run(tmp_path, 'codec', mode, r'''
import builtins
old_import = builtins.__import__
old_sys = inv.sys
old_compile = ca._compile
calls = []
def forbidden(*args, **kw):
    calls.append('import_or_compile')
    raise AssertionError('cached work')
class System:
    @property
    def modules(self):
        calls.append('enumerate')
        raise AssertionError('cached enumeration')
builtins.__import__ = ca._compile = forbidden
inv.sys = System()
try:
    try:
        consume()
        raise AssertionError('pending accepted')
    except ValueError as exc:
        assert str(exc) == 'pending_comparisons_unavailable'
finally:
    builtins.__import__, inv.sys, ca._compile = old_import, old_sys, old_compile
assert not calls and not a._unknown and a._generation == 0
assert list(a._pending) == [entry] and entry[1] is payload and not entry[2]
assert a._pending_index[id(code)] is entry
print(json.dumps({'calls': calls}))
''')


def test_settlement_rechecks_cut_after_previous_comparison(tmp_path):
    _run(tmp_path, 'codec', 'settle', r'''
second_code = compile('x = 2\n', str(root / 'second.py'), 'exec')
a._defer(second_code, None)
second = a._pending[1]
second_payload = second[1]
observe = a._observe
def interleave(*args):
    observe(*args)
    sys.modules[name] = Opaque()
a._observe = interleave
try:
    consume()
    raise AssertionError('stale cut accepted')
except ValueError as exc:
    assert str(exc) == 'opaque_module_unattested'
finally:
    sys.modules[name] = original
assert not hits and entry[2] and entry[1] is None
assert len(a._units) == 1
assert list(a._pending) == [second]
assert second[1] is second_payload and not second[2]
assert a._pending_index[id(second_code)] is second
print(json.dumps({'units': len(a._units), 'pending': len(a._pending)}))
''')


def test_completed_step_dequeues_without_another_iteration(tmp_path):
    _run(tmp_path, 'codec', 'entry', r'''
with a._lock:
    ordinary.settle_next(a)
assert not a._pending and entry[2] and entry[1] is None
assert not a._pending_index and len(a._units) == 1
print(json.dumps({'units': len(a._units)}))
''')


@pytest.mark.parametrize('drain_all', [False, True])
def test_reentrant_step_cannot_remove_the_next_execution(tmp_path, drain_all):
    _run(tmp_path, 'codec', 'entry', 'drain_all = ' + repr(drain_all) + r'''
second_code = compile('x = 2\n', str(root / 'second.py'), 'exec')
a._defer(second_code, None)
second = a._pending[1]
observe = a._observe
def interleave(*args):
    a._observe = observe
    observe(*args)
    if drain_all:
        a._settle()
    else:
        ordinary.settle_next(a)  # retire the already-settled current head
        assert a._pending[0] is second
a._observe = interleave
with a._lock:
    ordinary.settle_next(a)
assert entry[2] and len(a._units) == 1
if drain_all:
    assert not a._pending
else:
    assert list(a._pending) == [second] and not second[2]
    assert a._pending_index[id(second_code)] is second
print(json.dumps({'pending': len(a._pending)}))
''')


@pytest.mark.parametrize('reason', ['foreign_argument', 'foreign_ledger', 'stopping'])
def test_background_ineligible_owner_never_consumes(tmp_path, reason):
    _run(tmp_path, 'codec', 'entry', 'reason = ' + repr(reason) + r'''
a._demand.set()
pid = a._pid
if reason == 'foreign_argument':
    pid += 1
    a._pid = pid
    a._stopping = False
elif reason == 'foreign_ledger':
    a._pid += 1
    a._stopping = False
before = ordinary.settle_next
calls = []
def record(*args, **kw):
    calls.append(True)
    return before(*args, **kw)
ordinary.settle_next = record
a._settler = object()
a._settle_slowly(pid)
assert not calls and a._settler is None and not a._demand.is_set()
assert list(a._pending) == [entry] and not entry[2] and entry[1] is payload
print(json.dumps({'calls': calls}))
''')


@pytest.mark.parametrize('demanded', [False, True])
def test_background_pacing_and_empty_queue_do_not_retry(tmp_path, demanded):
    _run(tmp_path, 'codec', 'entry', 'demanded = ' + repr(demanded) + r'''
a._stopping = False
ca.SETTLE_DELAY = 0
if demanded:
    a._demand.set()
steps, sleeps = [], []
before = ordinary.settle_next
def record(*args, **kw):
    steps.append(True)
    return before(*args, **kw)
ordinary.settle_next = record
ordinary.sleep = lambda seconds: sleeps.append(seconds)
a._settler = object()
a._settle_slowly(a._pid)
assert len(steps) == 1, steps
assert len(sleeps) == (0 if demanded else 1), sleeps
assert not a._pending and len(a._units) == 1
assert a._settler is None and not a._demand.is_set()
print(json.dumps({'steps': len(steps), 'sleeps': len(sleeps)}))
''')


@pytest.mark.parametrize('exception', ['KeyboardInterrupt', 'SystemExit'])
@pytest.mark.parametrize('stage', ['preflight', 'comparison'])
@pytest.mark.parametrize('background', [False, True])
def test_interrupted_settlement_keeps_correct_custody(tmp_path, exception, stage, background):
    _run(tmp_path, 'codec', 'entry', f'fault = {exception}\nstage = {stage!r}\nbackground = {background!r}\n' + r'''
def interrupt(*args, **kw):
    raise fault('fixture interruption')
if stage == 'preflight':
    ordinary._strict_cut = interrupt
else:
    a._observe = interrupt
a._demand.set()
a._settler = object()
a._stopping = False
try:
    if background:
        a._settle_slowly(a._pid)
    else:
        with a._lock:
            ordinary.settle_next(a)
except fault:
    pass
else:
    raise AssertionError('interruption swallowed')
if stage == 'preflight':
    assert list(a._pending) == [entry] and not entry[2] and entry[1] is payload
    assert a._pending_index[id(code)] is entry and not a._unknown
else:
    assert not a._pending and entry[2] and entry[1] is None
    assert not a._pending_index and not a._tls.busy
    assert a._unknown == {'audit-error:' + fault.__name__}
if background:
    assert a._settler is None and not a._demand.is_set()
print(json.dumps({'stage': stage, 'background': background}))
''')


def test_expired_entry_preflight_keeps_payload_and_index(tmp_path):
    _run(tmp_path, 'codec', 'entry', r'''
try:
    with a._lock:
        a._settle_entry(entry, deadline=time.monotonic() - 1)
    raise AssertionError('expired comparison accepted')
except TimeoutError:
    pass
assert list(a._pending) == [entry] and entry[1] is payload and not entry[2]
assert a._pending_index[id(code)] is entry
assert not a._unknown and a._opaque_state == 0
print(json.dumps({'pending': len(a._pending)}))
''')

