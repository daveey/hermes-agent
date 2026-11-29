"""Flight-local, callback-free optional failure metadata; never an attestation."""
import json
import threading
from types import SimpleNamespace

import pytest

from gateway import code_provenance_control as pc
from hermes_cli import code_attestation as ca
from hermes_cli import code_attestation_inventory as inv
from tests.gateway import test_code_provenance_control as helpers

ledger = helpers.ledger
runtime = helpers.runtime

REASONS = ('retained_shape', 'retained_scan_runtime', 'snapshot_name', 'module_type',
    'namespace_shape', 'namespace_module_limit', 'namespace_total_limit', 'namespace_key',
    'namespace_scan_runtime', 'namespace_scan_type', 'filename_type', 'namespace_dynamic',
    'class_module_limit', 'class_total_limit', 'class_metadata_key', 'class_scan_runtime')


def carrier(reason='namespace_dynamic', message='module_metadata_unavailable'):
    error = ValueError(message)
    error._metadata_refusal_reason = reason
    return error


@pytest.fixture
def capture(runtime, monkeypatch):
    control = pc.CodeProvenanceControl(runtime[1])
    params = {'schema': 1, 'op': 'capture', 'expected': control.identity(), 'refresh_inventory': True}
    workers = []
    original = ca.diagnostic_snapshot
    def invoke(error):
        def fail(**kwargs):
            workers.append(threading.current_thread())
            raise error
        monkeypatch.setattr(ca, 'diagnostic_snapshot', fail)
        return control.handle(params, 'peer')
    yield SimpleNamespace(invoke=invoke, control=control, params=params, workers=workers,
                          original=original, runtime=runtime)
    for worker in workers:
        worker.join(3)
        assert not worker.is_alive()
    assert not pc._FLIGHT.locked()


def without_reason(result):
    assert 'metadata_refusal' not in result
    return helpers.capture_result(result)


@pytest.mark.parametrize('reason', REASONS)
def test_exact_carrier_emits_top_level_record_with_fixed_bytes(capture, reason):
    error = carrier(reason)
    result = capture.invoke(error)
    record = result.pop('metadata_refusal')
    assert record == {'schema': 1, 'reason': reason}
    assert set(record) == {'schema', 'reason'} and type(record['schema']) is int
    assert type(record['reason']) is str
    assert helpers.capture_result(result) == pc._error('module_metadata_unavailable')
    assert error.args == ('module_metadata_unavailable',)
    assert len(json.dumps({'metadata_refusal': record}).encode()) <= 128
    assert len(json.dumps(result).encode()) + 128 < pc.MAX_PAGE_BYTES
    assert not capture.control._snapshots and 'snapshot_id' not in result


@pytest.mark.parametrize('base', [ValueError, RuntimeError])
def test_sanitizer_literal_named_subclasses_cannot_supply_reason(capture, base):
    calls = []
    def attribute(self, name):
        calls.append(name)
        raise AssertionError('attribute callback')
    def stringify(self):
        calls.append('str')
        raise AssertionError('string callback')
    cls = type('module_metadata_unavailable', (base,), {'__getattribute__': attribute, '__str__': stringify})
    error = cls('private')
    object.__setattr__(error, '_metadata_refusal_reason', 'namespace_dynamic')
    assert without_reason(capture.invoke(error)) == pc._error('module_metadata_unavailable')
    assert calls == []


def test_exact_error_literal_is_independent(capture):
    error = carrier(message='entry_too_large')
    # Inspect extraction too: the waiter error guard would otherwise mask this gate.
    assert pc._metadata_reason(error, 'entry_too_large') is None
    assert without_reason(capture.invoke(error)) == pc._error('entry_too_large')


def test_exact_dict_guard_not_masked_by_unbound_get(capture):
    calls = []
    class Raw(dict):
        def get(self, key, default=None):
            calls.append(key)
            return 'namespace_dynamic'
    error = ValueError('module_metadata_unavailable')
    error.__dict__ = Raw(_metadata_refusal_reason='namespace_dynamic')
    assert without_reason(capture.invoke(error)) == pc._error('module_metadata_unavailable')
    assert calls == []


class HostileReason(str):
    def __hash__(self):
        raise AssertionError('reason hash callback')
    def __eq__(self, other):
        raise AssertionError('reason equality callback')


@pytest.mark.parametrize('reason', [None, True, {}, HostileReason('namespace_dynamic'),
                                   'unknown', 'x' * 10000])
def test_invalid_reason_never_dispatches_or_emits(capture, reason):
    error = carrier(reason)
    # A worker's stored sanitized error can mask extraction failure: assert the
    # callback-free extraction itself as well as the final omission contract.
    assert pc._metadata_reason(error, 'module_metadata_unavailable') is None
    assert without_reason(capture.invoke(error)) == pc._error('module_metadata_unavailable')


def test_missing_reason_and_arbitrary_attributes_are_not_examined(capture):
    error = ValueError('module_metadata_unavailable')
    error.private = object()
    assert without_reason(capture.invoke(error)) == pc._error('module_metadata_unavailable')


def test_store_before_extract_synthetic_failure_no_production_suppression(capture, monkeypatch):
    observed = []
    original_hook = threading.excepthook
    def hook(args):
        if args.thread in capture.workers and args.exc_type is MemoryError:
            observed.append(args.exc_type)
        else:
            original_hook(args)
    def fail(*args):
        raise MemoryError('synthetic extraction allocation failure')
    monkeypatch.setattr(threading, 'excepthook', hook)
    monkeypatch.setattr(pc, '_metadata_reason', fail)
    result = capture.invoke(carrier())
    for worker in capture.workers:
        worker.join(3)
        assert not worker.is_alive()
    assert without_reason(result) == pc._error('module_metadata_unavailable')
    assert observed == [MemoryError]


def test_annotation_memoryerror_uses_existing_generic_failure(capture, monkeypatch):
    def fail(reason):
        raise MemoryError('synthetic annotation failure')
    monkeypatch.setattr(inv, '_metadata_error', fail)
    def snapshot(**kwargs):
        capture.workers.append(threading.current_thread())
        inv._module_filename(object(), deadline=None, budget=[0])
    monkeypatch.setattr(ca, 'diagnostic_snapshot', snapshot)
    assert without_reason(capture.control.handle(capture.params, 'peer')) == pc._error('capture_failed')


def test_waiter_record_allocation_failure_propagates_releasing_flight(capture, monkeypatch):
    def fail(reason):
        raise MemoryError('synthetic waiter allocation failure')
    monkeypatch.setattr(pc, '_metadata_record', fail)
    with pytest.raises(MemoryError, match='synthetic waiter'):
        capture.invoke(carrier())
    assert not pc._FLIGHT.locked() and not capture.control._snapshots


def test_flight_local_records_no_stale_reason_or_snapshot_mutation(capture, monkeypatch):
    control = capture.control
    first = capture.invoke(carrier('namespace_dynamic'))
    second = capture.invoke(carrier('filename_type'))
    assert first['metadata_refusal'] is not second['metadata_refusal']
    first['metadata_refusal']['reason'] = 'tampered'
    assert second['metadata_refusal']['reason'] == 'filename_type'
    assert without_reason(capture.invoke(ValueError('module_metadata_unavailable'))) == pc._error('module_metadata_unavailable')
    monkeypatch.setattr(ca, 'diagnostic_snapshot', capture.original)
    success = control.handle(capture.params, 'peer')
    assert success['complete'] is True and 'metadata_refusal' not in success
    stored = control._snapshots['peer']
    old = json.dumps(control.handle(helpers.page_params(success), 'peer'), sort_keys=True)
    capture.invoke(carrier('module_type'))
    assert control._snapshots['peer'] is stored
    assert json.dumps(control.handle(helpers.page_params(success), 'peer'), sort_keys=True) == old


def test_observer_failure_wins_over_valid_reason(capture, monkeypatch):
    def fail(self):
        raise LookupError('observer private text')
    monkeypatch.setattr(pc.CaptureProgress, 'snapshot', fail)
    assert without_reason(capture.invoke(carrier())) == pc._error('capture_failed')


def test_no_diagnostics_copy_or_type_guard(capture, monkeypatch):
    # The recorder-owned snapshot is passed through without instrumentation reads.
    marker = object()
    monkeypatch.setattr(pc.CaptureProgress, 'snapshot', lambda self: marker)
    result = capture.invoke(carrier())
    assert result['diagnostics'] is marker
    assert result['metadata_refusal'] == {'schema': 1, 'reason': 'namespace_dynamic'}


def test_timeout_late_reason_retains_flight_and_old_pages(capture, monkeypatch):
    entered, release = threading.Event(), threading.Event()
    control = capture.control
    monkeypatch.setattr(ca, 'diagnostic_snapshot', capture.original)
    old = control.handle(capture.params, 'peer')
    stored = control._snapshots['peer']
    def blocked(**kwargs):
        capture.workers.append(threading.current_thread())
        entered.set()
        assert release.wait(8)
        raise carrier()
    monkeypatch.setattr(ca, 'diagnostic_snapshot', blocked)
    responses = []
    waiter = threading.Thread(target=lambda: responses.append(control.handle(capture.params, 'peer')))
    waiter.start()
    try:
        assert entered.wait(3)
        assert control.handle(capture.params, 'peer') == pc._error('capture_busy')
        waiter.join(4)
        assert not waiter.is_alive()
        assert without_reason(responses[0]) == pc._error('capture_timeout')
        frozen = json.dumps(responses[0], sort_keys=True)
        assert pc._FLIGHT.locked() and control._snapshots['peer'] is stored
        assert 'metadata_refusal' not in control.handle(helpers.page_params(old), 'peer')
    finally:
        release.set()
        waiter.join(4)
        for worker in capture.workers:
            worker.join(3)
    assert not pc._FLIGHT.locked()
    assert json.dumps(responses[0], sort_keys=True) == frozen
    assert control._snapshots['peer'] is stored


def test_exact_deadline_completed_error_drops_reason(capture, monkeypatch):
    ticks = SimpleNamespace(now=100)
    monkeypatch.setattr(pc, 'time', SimpleNamespace(monotonic=lambda: ticks.now))
    def expired(**kwargs):
        capture.workers.append(threading.current_thread())
        ticks.now = kwargs['deadline']
        raise carrier()
    monkeypatch.setattr(ca, 'diagnostic_snapshot', expired)
    assert without_reason(capture.control.handle(capture.params, 'peer')) == pc._error('capture_timeout')


def test_identity_changed_success_has_no_previous_reason(capture, monkeypatch):
    capture.invoke(carrier())
    def changed(**kwargs):
        capture.workers.append(threading.current_thread())
        result = capture.original(**kwargs)
        capture.runtime[1].session_runtime_descriptor['instance_id'] = 'changed'
        return result
    monkeypatch.setattr(ca, 'diagnostic_snapshot', changed)
    assert without_reason(capture.control.handle(capture.params, 'peer')) == pc._error('identity_changed')


class CollidingKey(str):
    calls = []
    result = True

    def __hash__(self):
        return hash('_metadata_refusal_reason')

    def __eq__(self, other):
        type(self).calls.append(other)
        return type(self).result


def colliding_error():
    CollidingKey.calls = []
    error = ValueError('module_metadata_unavailable')
    error.__dict__ = {CollidingKey('unrelated'): 'namespace_dynamic'}
    return error


def test_stored_key_collision_direct_extraction_is_callback_free():
    error = colliding_error()
    assert pc._metadata_reason(error, 'module_metadata_unavailable') is None
    assert CollidingKey.calls == []


def test_stored_key_collision_completed_capture_omits_reason(capture):
    error = colliding_error()
    assert without_reason(capture.invoke(error)) == pc._error('module_metadata_unavailable')
    assert CollidingKey.calls == []


def test_exact_key_still_found_beside_colliding_key(monkeypatch):
    monkeypatch.setattr(CollidingKey, 'result', False)
    error = carrier('namespace_dynamic')
    error.__dict__[CollidingKey('other')] = 'x'
    CollidingKey.calls = []
    assert pc._metadata_reason(error, 'module_metadata_unavailable') == 'namespace_dynamic'
    assert CollidingKey.calls == []


def test_attribute_dict_cap_boundary():
    at_cap = carrier('namespace_dynamic')
    for i in range(63):
        at_cap.__dict__[f'k{i}'] = i
    assert len(at_cap.__dict__) == 64
    assert pc._metadata_reason(at_cap, 'module_metadata_unavailable') == 'namespace_dynamic'
    over = carrier('namespace_dynamic')
    for i in range(64):
        over.__dict__[f'k{i}'] = i
    assert len(over.__dict__) == 65
    assert pc._metadata_reason(over, 'module_metadata_unavailable') is None
