"""Fixed candidate bounds for non-authoritative historical selections. [daveey]

A selection is data, never a receipt, activation, budget or accounting final.
The issuer separately validates native authority and closed original-source rows.
"""
from __future__ import annotations

import hashlib
import math
from pathlib import Path
import re
from typing import NamedTuple

from hermes_cli.kanban_selfwork_exception import Refused, TARGET, _strict
from hermes_cli.kanban_selfwork_local_source import digest

REQUEST = TARGET.request_id
DECISION = '3c2067cb-b5b7-41f6-af69-bf1aa8dc7e70'
EXPIRES = 1795912700
_DATA = Path(__file__).with_name('data') / 'usage_candidates'
_UUID = re.compile(r'[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}')
_TASK = re.compile(r't_[0-9a-f]{16}')
_COUNTERS = frozenset(('input_tokens', 'output_tokens', 'cache_read_tokens', 'cache_write_tokens'))


class Policy(NamedTuple):
    filename: str
    sha256: str
    cutoff: int
    max_pairs: int
    floor_key: str


_POLICIES = {
    'historical_native_choice_v1': Policy('historical-v1.json',
        'e6143765b6e69d0864b7680cabaaa3a32dcf6d5041eaf90e9f529994aac881b3', 1795653500, 41, 'lower_bound'),
    'amendment_native_choice_v1': Policy('amendment-v1.json',
        '67de998008164359b6f4988a926f38c457fe69be2e91321f98dd2077b3e62062', 1795653500, 92, 'known_lower_bound'),
    'modern_failed_singleton_native_choice_v1': Policy('modern-v1.json',
        '8a17190bdb10bcfa3601a975fb490c2635f069354d26971243df6af42712ff97', 1795658976, 1, 'lower_bound'),
}


def decode(raw):
    try:
        value = _strict(raw)
    except (ValueError, TypeError, UnicodeError):
        raise Refused('selection_json_invalid') from None
    if not isinstance(value, dict):
        raise Refused('selection_object_required')
    return value


def lower_bound(value):
    if not isinstance(value, dict) or set(value) - (_COUNTERS | {'cost_usd'}):
        raise Refused('selection_lower_bound_invalid')
    for key, number in value.items():
        if key in _COUNTERS:
            valid = type(number) is int and number >= 0
        else:
            valid = type(number) in (int, float) and math.isfinite(number) and number >= 0
        if not valid:
            raise Refused('selection_lower_bound_invalid')
    return dict(value)


def _entry(entry):
    if (not isinstance(entry, dict) or not {'run_uid', 'lower_bound'} <= set(entry)
            or set(entry) - {'run_uid', 'lower_bound', 'source_result_event_uid', 'original_source_gateway'}
            or not isinstance(entry['run_uid'], str) or not _UUID.fullmatch(entry['run_uid'])):
        raise Refused('selection_entry_invalid')
    result = dict(run_uid=entry['run_uid'], lower_bound=lower_bound(entry['lower_bound']))
    if 'source_result_event_uid' in entry:
        if (not isinstance(entry['source_result_event_uid'], str)
                or not _UUID.fullmatch(entry['source_result_event_uid'])
                or not isinstance(entry.get('original_source_gateway'), str)
                or not entry['original_source_gateway']):
            raise Refused('selection_source_invalid')
        result.update(source_result_event_uid=entry['source_result_event_uid'],
                      original_source_gateway=entry['original_source_gateway'])
    elif 'original_source_gateway' in entry:
        raise Refused('selection_source_invalid')
    return result


def candidate(kind):
    """Only packaged, byte-pinned candidates. No caller-supplied path is authority."""
    if not isinstance(kind, str) or kind not in _POLICIES:
        raise Refused('selection_authority_kind_invalid')
    policy = _POLICIES[kind]
    try:
        raw = (_DATA / policy.filename).read_bytes()
    except OSError:
        raise Refused('candidate_unavailable') from None
    if hashlib.sha256(raw).hexdigest() != policy.sha256:
        raise Refused('candidate_integrity')
    data = decode(raw)
    tasks = {}
    for task, entries in data['tasks'].items():
        converted = []
        for entry in entries:
            fields = dict(run_uid=entry['run_uid'], lower_bound=entry[policy.floor_key])
            if kind == 'modern_failed_singleton_native_choice_v1':
                fields.update(source_result_event_uid=entry['source_result_event_uid'],
                              original_source_gateway=entry['original_source_gateway'])
            converted.append(_entry(fields))
        tasks[task] = sorted(converted, key=lambda x: x['run_uid'])
    if sum(map(len, tasks.values())) != policy.max_pairs:
        raise Refused('candidate_count_invalid')
    return policy, tasks


def validate(value):
    """Strict nonempty subset; preserve known floors, UNKNOWN and source event identity.

    ``decision_operation`` names the unchanged original engineering decision only.
    Amendment issuance MUST ALSO discover/validate a new exact selected-digest native
    choice; this field cannot satisfy that missing authority requirement.
    """
    required = {'version', 'authority_kind', 'request', 'decision_operation', 'historical_cutoff',
                'proposal_sha256', 'tasks'}
    if not isinstance(value, dict) or set(value) != required:
        raise Refused('selection_fields_invalid')
    policy, allowed = candidate(value['authority_kind'])
    if (type(value['version']) is not int or value['version'] != 1 or value['request'] != REQUEST
            or value['decision_operation'] != DECISION or type(value['historical_cutoff']) is not int
            or value['historical_cutoff'] != policy.cutoff or value['proposal_sha256'] != policy.sha256):
        raise Refused('selection_identity_mismatch')
    tasks = value['tasks']
    if not isinstance(tasks, dict) or not tasks or len(tasks) > len(allowed):
        raise Refused('selection_tasks_invalid')
    selected, seen = {}, set()
    for task, entries in tasks.items():
        if (not isinstance(task, str) or not _TASK.fullmatch(task) or task not in allowed
                or not isinstance(entries, list) or not entries or len(entries) > len(allowed[task])):
            raise Refused('selection_task_bounds')
        selected[task] = []
        for entry in entries:
            clean = _entry(entry)
            if clean not in allowed[task] or clean['run_uid'] in seen:
                raise Refused('selection_pair_bounds')
            seen.add(clean['run_uid'])
            selected[task].append(clean)
        selected[task].sort(key=lambda x: x['run_uid'])
    return {**value, 'tasks': selected}


def selected_digest(value):
    return digest(validate(value))
