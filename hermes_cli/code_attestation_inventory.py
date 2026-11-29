"""Callback-free module metadata for diagnostic capture only, never authorization."""
from dataclasses import dataclass
from itertools import islice
import sys
from types import ModuleType

from hermes_cli.code_attestation_snapshot import ENCODER, MAX_ENTRY_BYTES, MAX_SNAPSHOT_BYTES, _preflight
from hermes_cli.code_inventory_diagnostics import preflight_inventory_import


@dataclass(frozen=True)
class ModuleInventoryResult:
    snapshot_entries: int
    normal_modules: int
    none_sentinels: int
    opaque_bindings: int
    retained_opaque_bindings: int
    scope: str = 'bounded_reference_cut_and_retained_history'


def validate_inventory_result(result):
    from hermes_cli.code_attestation import MAX_UNITS
    if type(result) is not ModuleInventoryResult:
        raise ValueError('module_inventory_unavailable')
    counts = (result.snapshot_entries, result.normal_modules, result.none_sentinels,
              result.opaque_bindings, result.retained_opaque_bindings)
    if any(type(n) is not int or not 0 <= n <= MAX_UNITS for n in counts):
        raise ValueError('module_inventory_unavailable')
    if result.normal_modules + result.none_sentinels + result.opaque_bindings != result.snapshot_entries:
        raise ValueError('module_inventory_unavailable')
    if result.opaque_bindings > result.retained_opaque_bindings:
        raise ValueError('module_inventory_unavailable')
    if type(result.scope) is not str or result.scope != 'bounded_reference_cut_and_retained_history':
        raise ValueError('module_inventory_unavailable')
    return result


def _poison(ledger):
    ledger._opaque_state = 2
    try:
        ledger.mark_unknown('opaque-state-unavailable')
    except Exception:  # health: allow BLE001 S110 -- allocation-independent state, not optional reason allocation, fences all readers
        pass


def _unavailable(ledger):
    _poison(ledger)
    return ValueError('opaque_state_unavailable')


def _name_preflight(name, deadline):
    if type(name) is not str:
        raise _metadata_error('snapshot_name')
    _preflight(name, float('inf') if deadline is None else deadline)


def _opaque_row(name, serial):
    return {'kind': 'opaque_module', 'schema': 1, 'name': name,
            'observation_id': serial, 'reason': 'module_type', 'value_kind': 'opaque',
            'filename': None, 'provenance': 'unknown', 'unknown_reason': f'opaque-module:{serial}'}


def _row_bytes(name, serial, deadline):
    row = _opaque_row(name, serial)
    _preflight(row, float('inf') if deadline is None else deadline)
    size = len(ENCODER.encode(row))
    if size > MAX_ENTRY_BYTES:
        raise ValueError('entry_too_large')
    return size + 1


def _validated_name_index(index, owned, deadline):
    from hermes_cli import code_attestation as ca
    checked, indexed = {}, 0
    for name, bucket in dict.items(index):
        ca._check_inventory_deadline(deadline)
        _name_preflight(name, deadline)
        if type(bucket) is not tuple or not bucket or len(bucket) > ca.MAX_UNITS:
            raise ValueError('opaque_state_unavailable')
        for number in bucket:
            ca._check_inventory_deadline(deadline)
            indexed += 1
            if indexed > len(owned):
                raise ValueError('opaque_state_unavailable')
            if type(number) is not int or number not in owned:
                raise ValueError('opaque_state_unavailable')
        checked[name] = bucket
    return checked


def _validate_opaque_state(ledger, *, deadline, appending=False):
    from hermes_cli import code_attestation as ca
    state = ledger.__dict__.get('_opaque_state')
    if type(state) is not int or state != (1 if appending else 0):
        raise ValueError('opaque_state_unavailable')
    try:
        rows, index = ledger._opaque_modules, ledger._opaque_by_name
        serial, size = ledger._opaque_next, ledger._opaque_bytes
        if type(rows) is not dict or type(index) is not dict:
            raise ValueError('opaque_state_unavailable')
        if len(index) > len(rows):
            raise ValueError('opaque_state_unavailable')
        if type(serial) is not int or serial != len(rows) + 1:
            raise ValueError('opaque_state_unavailable')
        if type(size) is not int or not 0 <= size <= MAX_SNAPSHOT_BYTES:
            raise ValueError('opaque_state_unavailable')
        if type(ledger._modules) is not dict or len(ledger._modules) + len(rows) > ca.MAX_UNITS:
            raise ValueError('opaque_state_unavailable')
        owned, expected, total = {}, {}, 0
        for key, row in dict.items(rows):
            ca._check_inventory_deadline(deadline)
            if type(key) is not int or not 1 <= key < serial:
                raise ValueError('opaque_state_unavailable')
            if type(row) is not tuple or len(row) != 4:
                raise ValueError('opaque_state_unavailable')
            value, observed_type, name, number = row
            if type(number) is not int or number != key:
                raise ValueError('opaque_state_unavailable')
            # This base descriptor validates a real type without consulting its metaclass.
            mro = type.__dict__['__mro__'].__get__(observed_type)
            if type(mro) is not tuple or not mro or mro[0] is not observed_type:
                raise ValueError('opaque_state_unavailable')
            if value is None or issubclass(observed_type, ModuleType):
                raise ValueError('opaque_state_unavailable')
            _name_preflight(name, deadline)
            total += _row_bytes(name, key, deadline)
            if total > MAX_SNAPSHOT_BYTES:
                raise ValueError('opaque_state_unavailable')
            owned[key] = row
            reason = f'opaque-module:{key}'
            if reason not in ledger._unknown or reason not in ledger._blocking_unknowns:
                raise ValueError('opaque_state_unavailable')
            expected.setdefault(name, []).append(key)
        checked = _validated_name_index(index, owned, deadline)
        expected = {name: tuple(sorted(numbers)) for name, numbers in expected.items()}
        if checked != expected or size != total:
            raise ValueError('opaque_state_unavailable')
        return owned, checked
    except (AttributeError, TypeError, ValueError, RuntimeError):
        raise _unavailable(ledger) from None


def diagnostic_module_cut(ledger, *, deadline):
    from hermes_cli import code_attestation as ca
    ledger._check_opaque_state()
    try:
        if type(sys.modules) is not dict:
            raise _metadata_error('snapshot_name')
        cut = tuple(islice(dict.items(sys.modules), ca.MAX_UNITS + 1))
        if len(cut) > ca.MAX_UNITS:
            ledger.mark_unknown('module-inventory-limit')
            raise ValueError('module_inventory_limit')
        for name, _ in cut:
            ca._check_inventory_deadline(deadline)
            _name_preflight(name, deadline)
        return cut
    except (ValueError, RuntimeError):
        _poison(ledger)
        raise


def _retain_opaque(ledger, name, value, *, deadline, validated=False):
    from hermes_cli import code_attestation as ca
    with ca.InventoryObservation(ledger, deadline=deadline, enabled=False):
        return _retain_opaque_locked(ledger, name, value, deadline=deadline, validated=validated)


def _retain_opaque_locked(ledger, name, value, *, deadline, validated=False):
    from hermes_cli import code_attestation as ca
    ledger._check_opaque_state()
    if not validated:
        _validate_opaque_state(ledger, deadline=deadline)
    try:
        _name_preflight(name, deadline)
        observed_type = type(value)
        for serial in ledger._opaque_by_name.get(name, ()):
            ca._check_inventory_deadline(deadline)
            row = ledger._opaque_modules[serial]
            if row[0] is value and row[1] is observed_type:
                return
        if len(ledger._modules) + len(ledger._opaque_modules) >= ca.MAX_UNITS:
            raise ValueError('module_inventory_limit')
    except (ValueError, RuntimeError):
        _poison(ledger)
        raise
    # No allocation or raw write may precede this preinitialized scalar fence.
    ledger._opaque_state = 1
    try:
        serial = ledger._opaque_next
        size = _row_bytes(name, serial, deadline)
        if ledger._opaque_bytes + size > MAX_SNAPSHOT_BYTES:
            raise ValueError('snapshot_too_large')
        row = (value, observed_type, name, serial)
        bucket = ledger._opaque_by_name.get(name, ()) + (serial,)
        ledger.mark_unknown(f'opaque-module:{serial}')
        ledger._opaque_modules[serial] = row
        ledger._opaque_by_name[name] = bucket
        ledger._opaque_bytes += size
        ledger._opaque_next += 1
        ledger._generation += 1
        _validate_append(ledger, name, serial, row, bucket, deadline)
        if not validated:
            _validate_opaque_state(ledger, deadline=deadline, appending=True)
    except BaseException:
        _poison(ledger)
        raise
    ledger._opaque_state = 0


def _validate_append(ledger, name, serial, row, bucket, deadline):
    """Validate one monotone delta; callers validate the whole cut at both ends."""
    from hermes_cli import code_attestation as ca
    ca._check_inventory_deadline(deadline)
    if type(ledger._opaque_state) is not int or ledger._opaque_state != 1:
        raise ValueError('opaque_state_unavailable')
    if ledger._opaque_modules[serial] is not row or ledger._opaque_by_name[name] is not bucket:
        raise ValueError('opaque_state_unavailable')
    if type(ledger._opaque_next) is not int or ledger._opaque_next != serial + 1:
        raise ValueError('opaque_state_unavailable')
    if type(ledger._opaque_bytes) is not int or not 0 <= ledger._opaque_bytes <= MAX_SNAPSHOT_BYTES:
        raise ValueError('opaque_state_unavailable')
    reason = f'opaque-module:{serial}'
    if reason not in ledger._unknown or reason not in ledger._blocking_unknowns:
        raise ValueError('opaque_state_unavailable')


def observe_opaque_bindings(ledger, cut, *, deadline, strict=False):
    from hermes_cli import code_attestation as ca
    with ca.InventoryObservation(ledger, deadline=deadline, enabled=False):
        return _observe_opaque_bindings_locked(ledger, cut, deadline=deadline, strict=strict)


def _observe_opaque_bindings_locked(ledger, cut, *, deadline, strict=False):
    _validate_opaque_state(ledger, deadline=deadline)
    retained = _retained_modules(ledger, deadline=deadline)
    for (name, _), (value, _) in retained.items():
        if value is not None and not issubclass(type(value), ModuleType):
            _retain_opaque_locked(ledger, name, value, deadline=deadline, validated=True)
    for name, value in cut:
        _name_preflight(name, deadline)
        if value is not None and not issubclass(type(value), ModuleType):
            _retain_opaque_locked(ledger, name, value, deadline=deadline, validated=True)
    _validate_opaque_state(ledger, deadline=deadline)
    if strict and ledger._opaque_modules:
        raise ValueError('opaque_module_unattested')


def opaque_metadata_rows(ledger, *, deadline):
    rows, _ = _validate_opaque_state(ledger, deadline=deadline)
    for serial, (_, _, name, _) in rows.items():
        yield _opaque_row(name, serial)

MAX_MODULE_NAMESPACE_ITEMS = 16384
MAX_INVENTORY_NAMESPACE_ITEMS = 1048576
_MODULE_DICT = ModuleType.__dict__['__dict__']


def _metadata_error(reason):
    error = ValueError('module_metadata_unavailable')
    error._metadata_refusal_reason = reason
    return error


def inventory_modules(ledger, *, deadline=None, progress=None):
    preflight_inventory_import(ledger, 'hermes_cli.code_attestation', deadline=deadline)
    from hermes_cli import code_attestation as ca
    with ca.InventoryObservation(ledger, deadline=deadline, enabled=False):
        return _inventory_modules_locked(ledger, deadline=deadline, progress=progress)


def _inventory_modules_locked(ledger, *, deadline=None, progress=None):
    from hermes_cli import code_attestation as ca
    completed = 0
    if progress is not None:
        progress.set_inventory('module_snapshot', completed)
    cut = diagnostic_module_cut(ledger, deadline=deadline)
    observe_opaque_bindings(ledger, cut, deadline=deadline)
    retained = _retained_modules(ledger, deadline=deadline)
    budget = [0]
    normal = none = opaque = 0
    for name, module in cut:
        if progress is not None:
            progress.set_inventory('module_metadata', completed)
        ca._check_inventory_deadline(deadline)
        if type(name) is not str:
            raise _metadata_error('snapshot_name')
        if module is not None and not issubclass(type(module), ModuleType):
            opaque += 1
            completed += 1
            continue
        if module is None:
            none += 1
        else:
            normal += 1
        try:
            filename = _module_filename(module, deadline=deadline, budget=budget)
        except ValueError:
            ledger.mark_unknown('module-metadata-unavailable')
            raise
        if progress is not None:
            progress.set_inventory('module_file', completed)
        ledger._module_file(name, filename)
        key = (name, id(module))
        previous = retained.get(key)
        if previous is not None and previous[0] is module and previous[1] == filename:
            pass
        elif len(ledger._modules) + len(ledger._opaque_modules) >= ca.MAX_UNITS:
            ledger.mark_unknown('module-inventory-limit')
            raise ValueError('module_inventory_limit')
        else:
            identity = (module, filename)
            ledger._modules[key] = identity
            retained[key] = identity
            ledger._generation += 1
        completed += 1
        if progress is not None:
            progress.set_inventory('module_file', completed)
    _validate_opaque_state(ledger, deadline=deadline)
    result = ModuleInventoryResult(len(cut), normal, none, opaque, len(ledger._opaque_modules))
    validate_inventory_result(result)
    if progress is not None:
        progress.set_inventory('finished', completed)
    return result


def _retained_modules(ledger, *, deadline):
    try:
        return _validated_retained_modules(ledger, deadline=deadline)
    except ValueError:
        # Invalid retained history is not a transient failed diagnostic. Cached
        # consumers must refuse even if allocation of the raw reason fails.
        _poison(ledger)
        raise


def _validated_retained_modules(ledger, *, deadline):
    from hermes_cli import code_attestation as ca
    retained = ledger._modules
    if type(retained) is not dict or len(retained) > ca.MAX_UNITS:
        raise _metadata_error('retained_shape')
    validated = {}
    try:
        for key, value in dict.items(retained):
            ca._check_inventory_deadline(deadline)
            if type(key) is not tuple or len(key) != 2:
                raise _metadata_error('retained_shape')
            if type(key[0]) is not str or type(key[1]) is not int:
                raise _metadata_error('retained_shape')
            _name_preflight(key[0], deadline)
            if type(value) is not tuple or len(value) != 2:
                raise _metadata_error('retained_shape')
            if value[1] is not None and type(value[1]) is not str:
                raise _metadata_error('retained_shape')
            validated[key] = value
    except RuntimeError:
        raise _metadata_error('retained_scan_runtime') from None
    return validated


def _module_filename(module, *, deadline, budget):
    from hermes_cli import code_attestation as ca
    ca._check_inventory_deadline(deadline)
    if module is None:
        return None
    # Test the real type, not module.__class__ (which can execute callbacks).
    # The base descriptor below bypasses subclass attribute/property overrides.
    if not issubclass(type(module), ModuleType):
        raise _metadata_error('module_type')
    try:
        namespace = _MODULE_DICT.__get__(module)
        if type(namespace) is not dict:
            raise _metadata_error('namespace_shape')
        filename, dynamic, count = None, False, 0
        for key, value in dict.items(namespace):
            ca._check_inventory_deadline(deadline)
            count += 1
            budget[0] += 1
            if count > MAX_MODULE_NAMESPACE_ITEMS or budget[0] > MAX_INVENTORY_NAMESPACE_ITEMS:
                raise _metadata_error('namespace_module_limit' if count > MAX_MODULE_NAMESPACE_ITEMS
                                      else 'namespace_total_limit')
            if type(key) is not str:
                raise _metadata_error('namespace_key')
            if key == '__file__':
                filename = value
            elif key == '__getattr__':
                dynamic = True
    except RuntimeError:
        raise _metadata_error('namespace_scan_runtime') from None
    except TypeError:
        raise _metadata_error('namespace_scan_type') from None
    if filename is not None and type(filename) is not str:
        raise _metadata_error('filename_type')
    if filename is None:
        if dynamic:
            raise _metadata_error('namespace_dynamic')
        try:
            _check_class_metadata(type(module), deadline=deadline, budget=budget)
        except RuntimeError:
            raise _metadata_error('class_scan_runtime') from None
    # A concrete raw namespace file is authoritative for diagnostics, even when
    # a subclass descriptor overrides ordinary access. Never invoke that access.
    return filename


def _check_class_metadata(cls, *, deadline, budget):
    from hermes_cli import code_attestation as ca
    # Base type descriptors bypass hostile metaclass attribute hooks too.
    mro = type.__dict__['__mro__'].__get__(cls)
    for base in mro:
        ca._check_inventory_deadline(deadline)
        if base is ModuleType or base is object:
            continue
        namespace = type.__dict__['__dict__'].__get__(base)
        count = 0
        for key in namespace:
            ca._check_inventory_deadline(deadline)
            count += 1
            budget[0] += 1
            if count > MAX_MODULE_NAMESPACE_ITEMS or budget[0] > MAX_INVENTORY_NAMESPACE_ITEMS:
                raise _metadata_error('class_module_limit' if count > MAX_MODULE_NAMESPACE_ITEMS
                                      else 'class_total_limit')
            if type(key) is not str or key in ('__file__', '__getattr__', '__getattribute__'):
                raise _metadata_error('class_metadata_key')
