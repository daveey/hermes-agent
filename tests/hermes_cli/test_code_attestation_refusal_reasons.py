"""Finite refusal labels do not relax raw metadata, callbacks or inventory bounds."""
from types import ModuleType, SimpleNamespace

import pytest

from hermes_cli import code_attestation as ca
from hermes_cli import code_attestation_inventory as inv
from tests.hermes_cli import test_code_attestation_inventory_metadata as metadata
from tests.hermes_cli import test_code_attestation_inventory_subclasses as subclasses


def refusal(reason, call):
    with pytest.raises(ValueError, match='^module_metadata_unavailable$') as caught:
        call()
    error = caught.value
    assert type(error) is ValueError
    assert error.args == ('module_metadata_unavailable',)
    assert error.__dict__ == {'_metadata_refusal_reason': reason}
    return error


def filename(module, budget=None):
    return inv._module_filename(module, deadline=None, budget=[0] if budget is None else budget)


@pytest.mark.parametrize('kind', ['map', 'key_type', 'key_short', 'key_long', 'name', 'identity',
                                 'bool_identity', 'value_type', 'value_short', 'value_long', 'filename'])
def test_reason_retained_shape(kind):
    module = object()
    key, value = ('module', id(module)), (module, None)
    keys = {'key_type': metadata.TupleSubclass(key), 'key_short': ('module',),
            'key_long': ('module', 1, 2), 'name': (metadata.HostileString('module'), 1),
            'identity': ('module', metadata.IntSubclass(1)), 'bool_identity': ('module', True)}
    values = {'value_type': metadata.TupleSubclass(value), 'value_short': (module,),
              'value_long': (module, None, None), 'filename': (module, metadata.HostileString('x'))}
    retained = {keys.get(kind, key): values.get(kind, value)} if kind != 'name' else {('module', 1): value}
    if kind == 'name':
        class Name(str):
            pass
        retained = {(Name('module'), 1): value}
    if kind == 'map':
        retained = metadata.DictSubclass(retained)
    ledger = SimpleNamespace(_modules=retained)
    refusal('retained_shape', lambda: inv._retained_modules(ledger, deadline=None))
    assert ledger._modules is retained


@pytest.mark.parametrize('retained_filename', [None, 'source.py'])
def test_reason_retained_map_limit_and_detachment(monkeypatch, retained_filename):
    monkeypatch.setattr(ca, 'MAX_UNITS', 1)
    retained = {('one', 1): (None, retained_filename)}
    ledger = SimpleNamespace(_modules=retained)
    assert inv._retained_modules(ledger, deadline=None) == retained
    assert inv._retained_modules(ledger, deadline=None) is not retained
    retained[('two', 2)] = (None, None)
    refusal('retained_shape', lambda: inv._retained_modules(ledger, deadline=None))


def test_reason_retained_runtime_mutation(monkeypatch):
    retained = {('one', 1): (None, None)}
    def check(deadline):
        retained[('two', 2)] = (None, None)
    monkeypatch.setattr(ca, '_check_inventory_deadline', check)
    error = refusal('retained_scan_runtime', lambda: inv._retained_modules(SimpleNamespace(_modules=retained), deadline=None))
    assert error.__suppress_context__ is True


@pytest.mark.parametrize('name', [None, 1, metadata.HostileString('ordinary')])
def test_reason_snapshot_nonexact_name(name, monkeypatch):
    from tests.hermes_cli.test_code_attestation_opaque import ledger as make_ledger
    ledger = make_ledger()
    # Insert the original hostile key, then restore its rejecting hash before
    # inventory: no callback is permitted during the actual operation.
    with monkeypatch.context() as setup:
        setup.setattr(metadata.HostileString, '__hash__', str.__hash__)
        cut = {name: None}
    monkeypatch.setattr(inv, 'sys', SimpleNamespace(modules=cut))
    refusal('snapshot_name', lambda: inv.inventory_modules(ledger))


def test_reason_opaque_module_value():
    refusal('module_type', lambda: filename(metadata.HostileFile()))
    assert filename(None) is None
    assert filename(ModuleType('ordinary')) is None


def test_reason_namespace_descriptor_shape_seam(monkeypatch):
    # Synthetic D1: the real builtin module descriptor always returns a dict.
    class Descriptor:
        def __get__(self, module):
            return metadata.DictSubclass()
    monkeypatch.setattr(inv, '_MODULE_DICT', Descriptor())
    refusal('namespace_shape', lambda: filename(ModuleType('ordinary')))


@pytest.mark.parametrize('key', ['__file__', '__getattr__'])
def test_reason_nonexact_instance_key(key):
    refusal('namespace_key', lambda: filename(metadata._colliding_module(key)))


@pytest.mark.parametrize('value', [metadata.HostileFile(), metadata.HostileString('source.py'), 1, False])
def test_reason_nonexact_filename(value):
    refusal('filename_type', lambda: filename(metadata._metadata_module('__file__', value)))


@pytest.mark.parametrize('value', [None, lambda name: pytest.fail('callback')])
@pytest.mark.parametrize('explicit_none', [False, True])
def test_reason_raw_getattr_without_file(value, explicit_none):
    module = metadata._metadata_module('__getattr__', value)
    if explicit_none:
        module.__file__ = None
    refusal('namespace_dynamic', lambda: filename(module))
    module.__file__ = ''
    assert filename(module) == ''


@pytest.mark.parametrize('kind,after', [(kind, after) for kind in
    ('attribute', 'property', 'getattr', 'getattribute', 'slot') for after in (False, True)
    if not (kind == 'slot' and after)])
@pytest.mark.parametrize('explicit_none', [False, True])
def test_reason_all_mro_opaque_keys(kind, after, explicit_none):
    module = subclasses._module(kind, mixin_after=after)
    namespace = ModuleType.__dict__['__dict__'].__get__(module)
    if explicit_none:
        namespace['__file__'] = None
    refusal('class_metadata_key', lambda: filename(module))
    namespace['__file__'] = 'concrete.py'
    assert filename(module) == 'concrete.py'


@pytest.mark.parametrize('failure,reason', [(RuntimeError, 'namespace_scan_runtime'),
    (RecursionError, 'namespace_scan_runtime'), (TypeError, 'namespace_scan_type')])
def test_reason_instance_typeerror_seam(monkeypatch, failure, reason):
    # Synthetic X2 injects at the existing item-deadline seam, without broadening try.
    checks = []
    def check(deadline):
        checks.append(deadline)
        if len(checks) == 2:
            raise failure('private text')
    monkeypatch.setattr(ca, '_check_inventory_deadline', check)
    error = refusal(reason, lambda: filename(ModuleType('ordinary')))
    assert error.__suppress_context__ is True


def test_reason_ordered_runtime_before_type(monkeypatch):
    class Both(RuntimeError, TypeError):
        pass
    def check(deadline):
        raise Both('private text')
    module = ModuleType('ordinary')
    original = ca._check_inventory_deadline
    calls = []
    def second(deadline):
        calls.append(deadline)
        if len(calls) == 2:
            check(deadline)
        return original(deadline)
    monkeypatch.setattr(ca, '_check_inventory_deadline', second)
    refusal('namespace_scan_runtime', lambda: filename(module))


def test_typeerror_outside_namespace_normalization_stays_typeerror(monkeypatch):
    def check(deadline):
        raise TypeError('outside')
    monkeypatch.setattr(ca, '_check_inventory_deadline', check)
    with pytest.raises(TypeError, match='^outside$'):
        filename(ModuleType('ordinary'))


def test_reason_instance_runtime_mutation(monkeypatch):
    module = ModuleType('ordinary')
    checks = []
    def check(deadline):
        checks.append(deadline)
        if len(checks) == 2:
            module.extra = None
    monkeypatch.setattr(ca, '_check_inventory_deadline', check)
    refusal('namespace_scan_runtime', lambda: filename(module))


def test_reason_class_runtime_mutation(monkeypatch):
    class Benign(ModuleType):
        pass
    module = Benign('ordinary')
    class_dict = type.__dict__['__dict__'].__get__(Benign)
    checks = []
    def check(deadline):
        checks.append(deadline)
        # initial module check + five module items + base-entry check + class item
        if len(checks) == 8:
            Benign.extra = None
    monkeypatch.setattr(ca, '_check_inventory_deadline', check)
    assert 'extra' not in class_dict
    refusal('class_scan_runtime', lambda: filename(module))


def test_class_typeerror_is_not_normalized(monkeypatch):
    class Benign(ModuleType):
        pass
    def fail(*args, **kwargs):
        raise TypeError('class seam')
    monkeypatch.setattr(inv, '_check_class_metadata', fail)
    with pytest.raises(TypeError, match='^class seam$'):
        filename(Benign('ordinary'))


@pytest.mark.parametrize('local,total', [(False, False), (True, False), (False, True), (True, True)])
@pytest.mark.parametrize('class_scan', [False, True])
def test_reason_caps_precedence_at_actual_constants(local, total, class_scan):
    limit = inv.MAX_MODULE_NAMESPACE_ITEMS
    if class_scan:
        attrs = {f'padding_{i}': None for i in range(limit - 2)}
        cls = type('Boundary', (ModuleType,), attrs)
        # Python inserts __module__ and __doc__, so exact local cap is exercised.
        assert len(type.__dict__['__dict__'].__get__(cls)) == limit
        if local:
            cls.extra = None
        size = limit + int(local)
        initial = inv.MAX_INVENTORY_NAMESPACE_ITEMS - size + int(total)
        call = lambda: inv._check_class_metadata(cls, deadline=None, budget=[initial])
        prefix = 'class'
    else:
        module = ModuleType('ordinary')
        module.__dict__.clear()
        module.__dict__.update({f'padding_{i}': None for i in range(limit + int(local))})
        size = limit + int(local)
        initial = inv.MAX_INVENTORY_NAMESPACE_ITEMS - size + int(total)
        call = lambda: filename(module, [initial])
        prefix = 'namespace'
    if local or total:
        refusal(prefix + ('_module_limit' if local else '_total_limit'), call)
    else:
        assert call() is None


def test_class_local_count_restarts_for_each_base():
    size = inv.MAX_MODULE_NAMESPACE_ITEMS // 2 + 1
    attrs = {f'padding_{i}': None for i in range(size - 2)}
    parent = type('ParentBoundary', (ModuleType,), dict(attrs))
    child = type('ChildBoundary', (parent,), dict(attrs))
    budget = [0]
    assert inv._check_class_metadata(child, deadline=None, budget=budget) is None
    assert budget == [size * 2]


def test_reason_class_total_includes_instance_and_bases():
    class Parent(ModuleType):
        parent = None
    class Child(Parent):
        child = None
    module = Child('ordinary')
    # Neither base alone is at its local cap; cumulative budget includes both.
    size = sum(len(type.__dict__['__dict__'].__get__(c)) for c in (Child, Parent)) + 5
    budget = [inv.MAX_INVENTORY_NAMESPACE_ITEMS - size]
    assert filename(module, budget) is None
    assert budget == [inv.MAX_INVENTORY_NAMESPACE_ITEMS]
    refusal('class_total_limit', lambda: filename(module, [inv.MAX_INVENTORY_NAMESPACE_ITEMS - size + 1]))


def test_reason_class_nonexact_key_synthetic_seam(monkeypatch):
    # Synthetic CK1: Python normally requires exact class namespace string keys.
    builtin_type = type
    class Descriptor:
        def __get__(self, cls):
            return {1: None}
    class TypeSeam:
        __dict__ = {'__mro__': type.__dict__['__mro__'], '__dict__': Descriptor()}
        def __call__(self, value):
            return builtin_type(value)
    monkeypatch.setattr(inv, 'type', TypeSeam(), raising=False)
    class Benign(ModuleType):
        pass
    refusal('class_metadata_key', lambda: inv._check_class_metadata(Benign, deadline=None, budget=[0]))
