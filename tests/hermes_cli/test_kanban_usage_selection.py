"""Non-authoritative selections cannot grow an approved historical candidate. [daveey]"""
import copy
import json

import pytest

from hermes_cli import kanban_usage_selection as selection
from hermes_cli.kanban_selfwork_exception import Refused


def manifest(kind='historical_native_choice_v1') -> dict:
    policy, candidate = selection.candidate(kind)
    task, entries = next(iter(candidate.items()))
    return dict(version=1, authority_kind=kind, request=selection.REQUEST,
                decision_operation=selection.DECISION, historical_cutoff=policy.cutoff,
                proposal_sha256=policy.sha256, tasks={task: entries[:1]})


@pytest.mark.parametrize('kind', ['historical_native_choice_v1', 'amendment_native_choice_v1',
                                  'modern_failed_singleton_native_choice_v1'])
def test_candidate_selection_is_data_not_authority(kind):
    raw = manifest(kind)
    validated = selection.validate(raw)
    assert validated == raw
    assert selection.selected_digest(raw) == selection.selected_digest(copy.deepcopy(raw))
    assert 'ratified' not in validated and 'active' not in validated


def test_canonical_sort_and_subset_identity():
    raw = manifest()
    _, candidate = selection.candidate(raw['authority_kind'])
    task = next(iter(raw['tasks']))
    raw['tasks'][task] = list(reversed(candidate[task]))
    canonical = selection.validate(raw)
    assert canonical['tasks'][task] == sorted(candidate[task], key=lambda x: x['run_uid'])
    assert selection.selected_digest(canonical) != selection.selected_digest(manifest())
    assert selection.selected_digest(canonical) != raw['proposal_sha256']


@pytest.mark.parametrize('field,value', [('version', True), ('version', 2), ('request', 'other'),
                                        ('decision_operation', 'other'), ('historical_cutoff', True),
                                        ('historical_cutoff', 1795912700), ('proposal_sha256', '0'*64),
                                        ('authority_kind', 'other'), ('force', True), ('tasks', {}),
                                        ('tasks', []), ('tasks', None)])
def test_root_mismatch_refuses(field, value):
    raw = manifest()
    raw[field] = value
    with pytest.raises(Refused):
        selection.validate(raw)


@pytest.mark.parametrize('mutation', ['duplicate', 'wrong-task', 'wrong-uid', 'upper-uid', 'future',
                                     'unknown-key', 'no-floor', 'false-floor', 'negative-floor',
                                     'string-floor', 'nan-floor', 'foreign-floor', 'extra-floor'])
def test_entry_mismatch_refuses(mutation):
    raw = manifest()
    task = next(iter(raw['tasks']))
    entry = raw['tasks'][task][0]
    changes = {
        'duplicate': lambda: raw['tasks'][task].append(copy.deepcopy(entry)),
        'wrong-task': lambda: raw['tasks'].update({'t_0000000000000000': raw['tasks'].pop(task)}),
        'wrong-uid': lambda: entry.update(run_uid='not-a-uuid'),
        'upper-uid': lambda: entry.update(run_uid=entry['run_uid'].upper()),
        'future': lambda: entry.update(run_uid='ffffffff-ffff-7fff-8fff-ffffffffffff'),
        'unknown-key': lambda: entry.update(usage_final=True),
        'no-floor': lambda: entry.pop('lower_bound'),
        'false-floor': lambda: entry.update(lower_bound={'cache_read_tokens': False}),
        'negative-floor': lambda: entry.update(lower_bound={'cache_read_tokens': -1}),
        'string-floor': lambda: entry.update(lower_bound={'cache_read_tokens': '0'}),
        'nan-floor': lambda: entry.update(lower_bound={'cost_usd': float('nan')}),
        'foreign-floor': lambda: entry.update(lower_bound={'other': 0}),
        'extra-floor': lambda: entry.update(lower_bound={'cache_read_tokens': 0}),
    }
    changes[mutation]()
    with pytest.raises(Refused):
        selection.validate(raw)


@pytest.mark.parametrize('raw', [b'{"version":1,"version":1}', b'{"n":NaN}', b'[]', b'null', b'\xff'])
def test_strict_input_refuses_ambiguous_or_malformed_bytes(raw):
    with pytest.raises(Refused):
        selection.decode(raw)


def test_duplicate_uid_across_tasks_is_not_two_pairs():
    raw = manifest()
    _, pairs = selection.candidate(raw['authority_kind'])
    task = next(iter(raw['tasks']))
    other = next(k for k in pairs if k != task)
    raw['tasks'][other] = copy.deepcopy(raw['tasks'][task])
    with pytest.raises(Refused):
        selection.validate(raw)


def test_modern_requires_original_event_and_partial_zero_fields():
    raw = manifest('modern_failed_singleton_native_choice_v1')
    task = next(iter(raw['tasks']))
    entry = raw['tasks'][task][0]
    assert entry['lower_bound'] == dict(input_tokens=0, output_tokens=0, cache_read_tokens=0, cache_write_tokens=0)
    assert entry['source_result_event_uid'] == '01a2159d-7ad8-7a4f-9e43-851d7a3be85c'
    entry['lower_bound'] = {}
    with pytest.raises(Refused):
        selection.validate(raw)


def test_file_integrity_not_json_reinterpretation(tmp_path, monkeypatch):
    policy, _ = selection.candidate('historical_native_choice_v1')
    altered = tmp_path / policy.filename
    altered.write_text(json.dumps({'tasks': {}}))
    monkeypatch.setattr(selection, '_DATA', tmp_path)
    with pytest.raises(Refused, match='candidate_integrity'):
        selection.candidate('historical_native_choice_v1')
