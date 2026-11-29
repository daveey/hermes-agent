"""Malformed retained histories refuse before hostile key/type callbacks."""
from types import ModuleType

import pytest

from hermes_cli import code_attestation_inventory as inv
from tests.hermes_cli.test_code_attestation_opaque import Hostile, ledger


@pytest.mark.parametrize('defect', [
    'rows_type', 'index_type', 'index_extra', 'serial_bool', 'serial_gap',
    'bytes_bool', 'bytes_negative', 'bytes_overflow', 'modules_type',
    'key_bool', 'key_zero', 'key_outside', 'row_list', 'row_short',
    'number_bool', 'number_mismatch', 'observed_nontype', 'observed_module',
    'none_value', 'name_nonstring', 'bytes_mismatch', 'missing_raw',
    'missing_blocking', 'bucket_list', 'bucket_empty', 'bucket_oversized',
    'bucket_nonint', 'bucket_unknown', 'bucket_duplicate', 'index_wrong_name',
])
def test_each_malformed_retained_shape_refuses(defect):
    a = ledger()
    inv._retain_opaque(a, 'x', Hostile(), deadline=None)
    row = a._opaque_modules[1]
    if defect == 'rows_type':
        a._opaque_modules = []
    elif defect == 'index_type':
        a._opaque_by_name = []
    elif defect == 'index_extra':
        a._opaque_by_name['other'] = (1,)
    elif defect.startswith('serial_'):
        a._opaque_next = True if defect == 'serial_bool' else 3
    elif defect.startswith('bytes_'):
        a._opaque_bytes = {'bytes_bool': True, 'bytes_negative': -1,
                           'bytes_overflow': inv.MAX_SNAPSHOT_BYTES + 1,
                           'bytes_mismatch': a._opaque_bytes + 1}[defect]
    elif defect == 'modules_type':
        a._modules = []
    elif defect.startswith('key_'):
        key = {'key_bool': True, 'key_zero': 0, 'key_outside': 2}[defect]
        a._opaque_modules = {key: row}
    elif defect == 'row_list':
        a._opaque_modules[1] = list(row)
    elif defect == 'row_short':
        a._opaque_modules[1] = row[:3]
    elif defect.startswith('number_'):
        a._opaque_modules[1] = (*row[:3], True if defect == 'number_bool' else 2)
    elif defect.startswith('observed_'):
        a._opaque_modules[1] = (row[0], object() if defect == 'observed_nontype' else ModuleType, *row[2:])
    elif defect == 'none_value':
        a._opaque_modules[1] = (None, *row[1:])
    elif defect == 'name_nonstring':
        a._opaque_modules[1] = (*row[:2], None, row[3])
    elif defect.startswith('missing_'):
        (a._unknown if defect == 'missing_raw' else a._blocking_unknowns).clear()
    elif defect.startswith('bucket_'):
        a._opaque_by_name['x'] = {'bucket_list': [1], 'bucket_empty': (),
            'bucket_oversized': (1,) * 16385, 'bucket_nonint': (True,),
            'bucket_unknown': (2,), 'bucket_duplicate': (1, 1)}[defect]
    else:
        a._opaque_by_name = {'other': (1,)}
    with pytest.raises(ValueError, match='opaque_state_unavailable'):
        inv._validate_opaque_state(a, deadline=None)
    assert a._opaque_state == 2
    assert 'opaque-state-unavailable' in a._blocking_unknowns


@pytest.mark.parametrize('location', ['row_key', 'index_name', 'row_name', 'bucket_number'])
def test_hostile_retained_keys_never_hash_or_compare_during_validation(location):
    class Key(str):
        armed = False
        def __hash__(self):
            if self.armed:
                pytest.fail('unvalidated key hashed')
            return str.__hash__(self)
        def __eq__(self, other):
            if self.armed:
                pytest.fail('unvalidated key compared')
            return str.__eq__(self, other)
    a = ledger()
    inv._retain_opaque(a, 'x', Hostile(), deadline=None)
    key = Key('x')
    row = a._opaque_modules[1]
    if location == 'row_key':
        a._opaque_modules = {key: row}
    elif location == 'index_name':
        a._opaque_by_name = {key: (1,)}
    elif location == 'row_name':
        a._opaque_modules[1] = (*row[:2], key, row[3])
    else:
        a._opaque_by_name['x'] = (key,)
    Key.armed = True
    try:
        with pytest.raises(ValueError, match='opaque_state_unavailable'):
            inv._validate_opaque_state(a, deadline=None)
        assert a._opaque_state == 2
    finally:
        Key.armed = False
