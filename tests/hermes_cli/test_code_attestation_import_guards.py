"""Bounded prerequisite-cut guards, distinct from real cold-import integration."""
import threading
from types import ModuleType, SimpleNamespace

import pytest

from hermes_cli import code_attestation as ca
from hermes_cli import code_inventory_diagnostics as ordinary


def ledger():
    value = object.__new__(ca.Attestation)
    value._lock = threading.RLock()
    value._unknown, value._blocking_unknowns, value._extension_unknowns = set(), set(), set()
    value._generation = 0
    ordinary.initialize_opaque_state(value)
    return value


def cut(monkeypatch, modules):
    monkeypatch.setattr(ordinary, 'sys', SimpleNamespace(modules=modules, builtin_module_names=('builtin',)))


def base():
    # Even a synthetic import graph has a normal loader operand. Keep the
    # builtin metadata seam below independent of missing loader prerequisites.
    return {'hermes_cli': ModuleType('hermes_cli'),
            'hermes_cli.code_attestation': ca,
            '_io': ModuleType('_io'),
            'target': ModuleType('target')}


def assert_poisoned(value):
    assert value._opaque_state == 2
    value._unknown.clear()
    value._blocking_unknowns.clear()
    with pytest.raises(ValueError, match='^opaque_state_unavailable$'):
        value.latched_unknowns()
    with pytest.raises(ValueError, match='^opaque_state_unavailable$'):
        value.quiet_unknown_partition(inventory=False)


@pytest.mark.parametrize('position', ['binding', 'parent', 'attribute'])
@pytest.mark.parametrize('shape', ['opaque', 'none', 'subclass'])
def test_import_operand_types_refuse_without_callbacks(monkeypatch, position, shape):
    calls = []

    class Hostile(ModuleType if shape == 'subclass' else object):
        def __getattribute__(self, name):
            calls.append(name)
            raise AssertionError(name)

    bad = None if shape == 'none' else (Hostile('bad') if shape == 'subclass' else Hostile())
    modules = base()
    modules['package'] = ModuleType('package')
    modules['package.child'] = ModuleType('package.child')
    if position == 'binding':
        modules['package.child'] = bad
    elif position == 'parent':
        modules['package'] = bad
    else:
        modules['package'].__dict__['child'] = bad
    cut(monkeypatch, modules)
    value = ledger()
    with pytest.raises(ValueError, match='^module_import_unavailable$'):
        ordinary.preflight_inventory_import(value, 'package.child')
    assert not calls
    assert_poisoned(value)


@pytest.mark.parametrize('shape', ['subclass', 'key', 'long-key', 'overflow'])
@pytest.mark.parametrize('parent', [False, True])
def test_namespace_shape_bounds_precede_hashing(monkeypatch, shape, parent):
    calls = []

    class Key(str):
        def __hash__(self):
            calls.append('hash')
            return str.__hash__(self)

        def __eq__(self, other):
            calls.append('eq')
            return str.__eq__(self, other)

    class Namespace(dict):
        def items(self):
            calls.append('items')
            raise AssertionError('items')

    namespace = base()
    limit = 1048576 if parent else 16384
    if shape == 'subclass':
        namespace = Namespace(namespace)
    elif shape == 'key':
        namespace[Key('other')] = ModuleType('target')
    elif shape == 'long-key':
        namespace['x' * (240 * 1024 + 1)] = None
    else:
        namespace.update((f'padding{n}', None) for n in range(limit + 1))
    calls.clear()
    value = ledger()
    if parent:
        # The raw ModuleType dictionary cannot be replaced with a subclass;
        # exercise that exact-container clause directly for this impossible
        # product shape, while real package dictionaries cover other cases.
        if shape == 'subclass':
            with pytest.raises(ValueError, match='^module_import_unavailable$'):
                ordinary._import_namespace(namespace, limit, None)
            assert not calls
            return
        package = ModuleType('package')
        package.__dict__.update(namespace)
        modules = base() | {'package': package, 'package.child': ModuleType('package.child')}
    else:
        modules = namespace
    calls.clear()
    cut(monkeypatch, modules)
    with pytest.raises(ValueError, match='^module_import_unavailable$'):
        ordinary.preflight_inventory_import(value, 'package.child' if parent else 'target')
    assert not calls
    assert_poisoned(value)


def test_namespace_overflow_refuses_before_copy(monkeypatch):
    def forbidden_copy(*args):
        raise AssertionError('oversized namespace was copied')

    monkeypatch.setattr(ordinary, 'islice', forbidden_copy)
    with pytest.raises(ValueError, match='^module_import_unavailable$'):
        ordinary._import_namespace({'a': None, 'b': None}, 1, None)


@pytest.mark.parametrize('invalid', [False, True])
def test_preflight_releases_lock_on_success_and_refusal(monkeypatch, invalid):
    value = ledger()
    cut(monkeypatch, base() | ({'target': object()} if invalid else {}))
    if invalid:
        with pytest.raises(ValueError, match='^module_import_unavailable$'):
            ordinary.preflight_inventory_import(value, 'target')
    else:
        ordinary.preflight_inventory_import(value, 'target')
    assert not value._lock._is_owned()
    acquired = []

    def contender():
        held = value._lock.acquire(timeout=1)
        acquired.append(held)
        if held:
            value._lock.release()

    thread = threading.Thread(target=contender)
    thread.start()
    thread.join(5)
    assert not thread.is_alive()
    assert acquired == [True]


def test_preflight_lock_timeout_does_not_scan_or_release_foreign_lock(monkeypatch):
    class Unavailable:
        def acquire(self, *, timeout):
            assert timeout == 0.25
            return False

        def release(self):
            raise AssertionError('released unowned lock')

    class NoModules:
        @property
        def modules(self):
            raise AssertionError('scan after lock timeout')

    value = ledger()
    value._lock = Unavailable()
    monkeypatch.setattr(ordinary, 'monotonic', lambda: 10.0)
    monkeypatch.setattr(ordinary, 'sys', NoModules())
    with pytest.raises(TimeoutError, match='inventory budget exhausted'):
        ordinary.preflight_inventory_import(value, 'target', deadline=10.25)
    assert value._opaque_state == 0


def test_namespace_second_bound_handles_growth_during_copy(monkeypatch):
    # Controlled iterator boundary: a changing exact dict may outgrow the first
    # len check. Do not replace the actual second bound with a fake refusal.
    monkeypatch.setattr(ordinary, 'islice', lambda entries, limit: [('a', None), ('b', None)])
    with pytest.raises(ValueError, match='^module_import_unavailable$'):
        ordinary._import_namespace({}, 1, None)


@pytest.mark.parametrize('missing', ['package', 'unlisted'])
def test_missing_unlisted_dependency_refuses(monkeypatch, missing):
    modules = base()
    modules['package.child'] = ModuleType('package.child')
    cut(monkeypatch, modules)
    value = ledger()
    with pytest.raises(ValueError, match='^module_import_unavailable$'):
        ordinary.preflight_inventory_import(value, 'package.child' if missing == 'package' else 'unlisted')
    assert_poisoned(value)


def test_warm_graph_does_not_touch_unneeded_file_loader(monkeypatch):
    class Opaque:
        def __getattribute__(self, name):
            raise AssertionError('unneeded loader callback: ' + name)

    cut(monkeypatch, base() | {'_io': Opaque()})
    monkeypatch.setattr(ordinary, '_COLD_IMPORTS', {'cold': ()})
    value = ledger()
    ordinary.preflight_inventory_import(value, 'target')
    assert value._opaque_state == 0
    with pytest.raises(ValueError, match='^module_import_unavailable$'):
        ordinary.preflight_inventory_import(value, 'cold')
    assert_poisoned(value)


def test_graph_traverses_only_cold_edges_and_terminates_cycle(monkeypatch):
    modules = base()
    modules['unrelated'] = object()
    # A top-level import has no parent, even if the empty key is occupied.
    modules[''] = object()
    cut(monkeypatch, modules)
    monkeypatch.setattr(ordinary, '_COLD_IMPORTS', {'cold': ('cycle', 'builtin'), 'cycle': ('cold',),
                                                'target': ('unlisted',)})
    value = ledger()
    ordinary.preflight_inventory_import(value, 'cold', deadline=ordinary.monotonic() + 2)
    ordinary.preflight_inventory_import(value, 'target')
    assert value._opaque_state == 0
    assert value.latched_unknowns() == ()


@pytest.mark.parametrize('leaf', ['_opcode', '_tokenize'])
def test_native_leaf_can_be_cold_without_builtin_registration(monkeypatch, leaf):
    # Build-metadata seam: these extensions can be built in or dynamically
    # linked. The local interpreters build both in, masking missing graph leaves
    # behind builtin_module_names. Keep real graph traversal and refusal logic.
    cut(monkeypatch, base())
    value = ledger()
    ordinary.preflight_inventory_import(value, leaf)
    assert value._opaque_state == 0
    assert value.latched_unknowns() == ()
    with pytest.raises(ValueError, match='^module_import_unavailable$'):
        ordinary.preflight_inventory_import(value, 'unlisted_native_extension')
    assert_poisoned(value)


def test_deadline_is_shared_and_does_not_poison_healthy_state(monkeypatch):
    cut(monkeypatch, base())
    value = ledger()
    monkeypatch.setattr(ordinary, 'monotonic', lambda: 12.0)
    ordinary.preflight_inventory_import(value, 'target', deadline=13.0)
    with pytest.raises(TimeoutError, match='inventory budget exhausted'):
        ordinary.preflight_inventory_import(value, 'target', deadline=12.0)
    assert value._opaque_state == 0
    assert value.latched_unknowns() == ()


@pytest.mark.parametrize('with_progress', [False, True])
def test_capture_snapshot_preserves_optional_progress_call_shape(monkeypatch, with_progress):
    from hermes_cli import code_attestation_snapshot as snapshots

    value = ledger()
    progress = object() if with_progress else None
    deadline = ordinary.monotonic() + 2
    calls = []
    result = object()

    def capture(target, **kwargs):
        calls.append((target, kwargs))
        return result

    monkeypatch.setattr(snapshots, 'snapshot', capture)
    assert ordinary.capture_snapshot(value, deadline=deadline, progress=progress) is result
    expected: dict[str, object] = {'deadline': deadline}
    if with_progress:
        expected['progress'] = progress
    assert calls == [(value, expected)]


def test_cached_helper_and_cached_readers_do_not_enumerate(monkeypatch):
    sentinel = object()
    monkeypatch.setattr(ordinary, '_inventory_helper', sentinel)

    class NoModules:
        @property
        def modules(self):
            raise AssertionError('cached path enumerated')

    monkeypatch.setattr(ordinary, 'sys', NoModules())
    value = ledger()
    assert ordinary._resolve_inventory_helper(value) is sentinel
    assert value.latched_unknowns() == ()
    assert all(not items for items in value.quiet_unknown_partition(inventory=False))


@pytest.mark.parametrize('reason_fails', [False, True])
def test_import_poison_cannot_be_cleared_by_inflight_append(monkeypatch, reason_fails):
    from hermes_cli import code_attestation_inventory as inventory

    value = ledger()
    value._modules = {}
    validation = threading.Event()
    attempted = threading.Event()
    release = threading.Event()
    errors = []
    real_lock = value._lock

    class Lock:
        def acquire(self, *args, **kwargs):
            if threading.current_thread().name == 'import-contender':
                attempted.set()
            return real_lock.acquire(*args, **kwargs)

        def release(self):
            real_lock.release()

        def _is_owned(self):
            return real_lock._is_owned()

        def __enter__(self):
            self.acquire()
            return self

        def __exit__(self, *args):
            self.release()

    value._lock = Lock()
    original_validate = inventory._validate_append

    def at_final_validation(*args):
        original_validate(*args)
        validation.set()
        assert release.wait(10), 'append was not released'

    monkeypatch.setattr(inventory, '_validate_append', at_final_validation)
    original_reason = value.mark_unknown

    def report(reason):
        # Same lock boundary as real mark_unknown, with optional allocation
        # failure AFTER ownership; this preserves the contested ordering.
        if reason == 'opaque-state-unavailable' and reason_fails:
            with value._lock:
                raise MemoryError('optional reason')
        original_reason(reason)

    value.mark_unknown = report
    cut(monkeypatch, base() | {'target': object()})

    def append():
        try:
            inventory._retain_opaque(value, 'opaque', object(), deadline=None, validated=True)
        except ValueError as exc:
            if str(exc) != 'opaque_state_unavailable':
                errors.append(exc)
        except BaseException as exc:
            errors.append(exc)

    def refuse():
        try:
            ordinary.preflight_inventory_import(value, 'target')
        except ValueError as exc:
            assert str(exc) == 'module_import_unavailable'
        except BaseException as exc:
            errors.append(exc)
        else:
            errors.append(AssertionError('import accepted'))

    checked = threading.Event()
    scan = threading.Event()
    original_namespace = ordinary._import_namespace
    scan_owned = []

    def after_state_check(*args):
        if threading.current_thread().name == 'import-contender':
            scan_owned.append(real_lock._is_owned())
            checked.set()
            assert scan.wait(10)
        return original_namespace(*args)

    monkeypatch.setattr(ordinary, '_import_namespace', after_state_check)
    appender = threading.Thread(target=append, name='append-owner')
    contender = threading.Thread(target=refuse, name='import-contender')
    contender.start()
    try:
        assert checked.wait(10)
        if scan_owned[0]:
            # A serialized scanner finishes refusal before the append can
            # start. The older unlocked scanner takes the forced race below.
            scan.set()
            contender.join(10)
            appender.start()
        else:
            appender.start()
            assert validation.wait(10)
            attempted.clear()
            scan.set()
            assert attempted.wait(10)
    finally:
        scan.set()
        release.set()
        if appender.ident is not None:
            appender.join(10)
        if contender.ident is not None:
            contender.join(10)
    assert not appender.is_alive() and not contender.is_alive()
    assert not errors, errors
    assert_poisoned(value)


def test_state_fence_runs_before_namespace_access(monkeypatch):
    class NoModules:
        @property
        def modules(self):
            raise AssertionError('poisoned path enumerated')

    monkeypatch.setattr(ordinary, 'sys', NoModules())
    value = ledger()
    value._opaque_state = 2
    with pytest.raises(ValueError, match='^opaque_state_unavailable$'):
        ordinary.preflight_inventory_import(value, 'target')
