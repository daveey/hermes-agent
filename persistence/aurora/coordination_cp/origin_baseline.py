"""Authenticate immutable source evidence separately from live route counters.

Only this retained-origin reader opens the sealed auxiliary source, read-only.
It never freezes, repairs, republishes or grants execution authority.
"""
from __future__ import annotations

import hashlib
import json

from ...migrations.retained_coordination import RetainedCoordinationSource
from . import origin_source


# Note delivery may refresh display counters, not reset/resume/security state.
_MUTABLE = frozenset({'updated_at', 'display_name', 'input_tokens', 'output_tokens',
    'cache_read_tokens', 'cache_write_tokens', 'total_tokens', 'estimated_cost_usd',
    'cost_status', 'last_prompt_tokens'})


def read(local, owner, sid, marker):
    """Read the original sealed epoch, never the current physical epoch."""
    if not isinstance(local, RetainedCoordinationSource) or not local.read_only:
        origin_source.refuse()
    frozen = origin_source.read(local, owner, sid, marker['source_epoch'])
    authenticate(frozen, owner, sid, marker)
    return frozen


def authenticate(frozen, owner, sid, marker):
    if (not isinstance(frozen, origin_source.FrozenClosure) or frozen.owner != owner
            or frozen.session_id != sid or type(frozen.epoch) is not int
            or frozen.epoch != marker['source_epoch']
            or origin_source._encode(marker) != origin_source._encode(dict(version=1, representation='retained_auxiliary_closure_not_source_original',
                sha256=hashlib.sha256(frozen.payload.encode()).hexdigest(), source_epoch=frozen.epoch, **frozen.owner.wire()))):
        origin_source.refuse()


def _object(pairs):
    result = {}
    for key, value in pairs:
        if key in result or '\x00' in key:
            origin_source.refuse()
        result[key] = value
    return result


def _entry(raw):
    from gateway.session import SessionEntry
    data = json.loads(raw.split('\x00', 1)[0], object_pairs_hook=_object)
    # Enforce finite, bounded JSON before normalization can hide invalid values.
    origin_source._encode(data)
    canonical = SessionEntry.from_dict(data).to_dict()
    if set(data) - set(canonical):
        origin_source.refuse()
    # Normalization is allowed to add defaults, not discard or sanitize a field.
    for key, value in data.items():
        if key == 'origin':
            if type(value) is not dict or set(value) - set(canonical[key]):
                origin_source.refuse()
            for name, item in value.items():
                if origin_source._encode(item) != origin_source._encode(canonical[key][name]):
                    origin_source.refuse()
        elif origin_source._encode(value) != origin_source._encode(canonical[key]):
            origin_source.refuse()
    return canonical


def validate_routes(original, current):
    """Permit only bounded note-display lifecycle fields; retain route identity."""
    if (len(original) != 1 or len(current) != 1
            or original[0]['scope'] != current[0]['scope']
            or original[0]['session_key'] != current[0]['session_key']):
        origin_source.refuse()
    before, after = _entry(original[0]['entry_json']), _entry(current[0]['entry_json'])
    if origin_source._encode({k: v for k, v in before.items() if k not in _MUTABLE}) != origin_source._encode(
            {k: v for k, v in after.items() if k not in _MUTABLE}):
        origin_source.refuse()
    if (after['display_name'] is not None and type(after['display_name']) is not str
            or type(after['cost_status']) is not str):
        origin_source.refuse()
    for key in _MUTABLE - {'updated_at', 'display_name', 'cost_status'}:
        types = (int, float) if key == 'estimated_cost_usd' else (int,)
        if type(after[key]) not in types or after[key] < 0:
            origin_source.refuse()
    return after
