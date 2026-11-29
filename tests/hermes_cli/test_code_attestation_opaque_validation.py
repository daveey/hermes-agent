"""Independent malformed-result and append-delta contracts for opaque inventory."""
from dataclasses import replace

import pytest

from hermes_cli import code_attestation as ca
from hermes_cli import code_attestation_inventory as inv
from tests.hermes_cli.test_code_attestation_opaque import ledger


@pytest.mark.parametrize('counts', [
    (True, 1, 0, 0, 0),
    (-1, -1, 0, 0, 0),
    (ca.MAX_UNITS + 1, ca.MAX_UNITS + 1, 0, 0, 0),
    (1, 0, 0, 0, 0),
    (1, 0, 0, 1, 0),
])
def test_result_validation_rejects_independent_count_defects(counts):
    result = inv.ModuleInventoryResult(*counts)
    with pytest.raises(ValueError, match='module_inventory_unavailable'):
        inv.validate_inventory_result(result)


@pytest.mark.parametrize('scope', [None, 'other'])
def test_result_scope_is_closed(scope):
    result = replace(inv.ModuleInventoryResult(0, 0, 0, 0, 0), scope=scope)
    with pytest.raises(ValueError, match='module_inventory_unavailable'):
        inv.validate_inventory_result(result)


def test_result_validation_keeps_healthy_boundary_counts():
    for result in (inv.ModuleInventoryResult(0, 0, 0, 0, 0),
                   inv.ModuleInventoryResult(ca.MAX_UNITS, 0, 0, ca.MAX_UNITS, ca.MAX_UNITS)):
        assert inv.validate_inventory_result(result) is result


def test_row_encoded_envelope_not_only_name_has_entry_bound():
    # Name alone fits; the closed metadata envelope pushes the actual row over.
    overhead = len(inv.ENCODER.encode(inv._opaque_row('', 1)))
    name = 'x' * (inv.MAX_ENTRY_BYTES - overhead + 1)
    inv._name_preflight(name, None)
    inv._preflight(inv._opaque_row(name, 1), float('inf'))
    with pytest.raises(ValueError, match='entry_too_large'):
        inv._row_bytes(name, 1, None)


def test_direct_retain_validates_existing_history_before_reusing_binding():
    a, value = ledger(), object()
    inv._retain_opaque(a, 'x', value, deadline=None)
    a._opaque_bytes += 1
    with pytest.raises(ValueError, match='opaque_state_unavailable'):
        inv._retain_opaque(a, 'x', value, deadline=None)
    assert a._opaque_state == 2


@pytest.mark.parametrize('field,value', [
    ('_opaque_state', 0), ('_opaque_state', True),
    ('_opaque_next', 3), ('_opaque_next', True),
    ('_opaque_bytes', -1), ('_opaque_bytes', True),
    ('_opaque_bytes', inv.MAX_SNAPSHOT_BYTES + 1),
])
def test_append_delta_rejects_each_scalar_before_settling(field, value):
    a = ledger()
    inv._retain_opaque(a, 'x', object(), deadline=None)
    row, bucket = a._opaque_modules[1], a._opaque_by_name['x']
    a._opaque_state = 1
    setattr(a, field, value)
    with pytest.raises(ValueError, match='opaque_state_unavailable'):
        inv._validate_append(a, 'x', 1, row, bucket, None)


@pytest.mark.parametrize('field', ['_opaque_modules', '_opaque_by_name', '_unknown', '_blocking_unknowns'])
def test_append_delta_rejects_lost_publication_before_settling(field):
    a = ledger()
    inv._retain_opaque(a, 'x', object(), deadline=None)
    row, bucket = a._opaque_modules[1], a._opaque_by_name['x']
    a._opaque_state = 1
    if field == '_opaque_modules':
        a._opaque_modules[1] = (*row,)
        assert a._opaque_modules[1] is not row
    elif field == '_opaque_by_name':
        a._opaque_by_name['x'] = (*bucket,)
        assert a._opaque_by_name['x'] is not bucket
    else:
        getattr(a, field).clear()
    with pytest.raises(ValueError, match='opaque_state_unavailable'):
        inv._validate_append(a, 'x', 1, row, bucket, None)


def test_append_delta_healthy_control():
    a = ledger()
    inv._retain_opaque(a, 'x', object(), deadline=None)
    a._opaque_state = 1
    inv._validate_append(a, 'x', 1, a._opaque_modules[1], a._opaque_by_name['x'], None)
