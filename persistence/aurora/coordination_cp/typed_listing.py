"""Explicit legacy listing projections. No source cells or mutation authority.

Only the selected target's rich projection/messages are read. Unknown source
order stays None; CP message IDs are used solely for observational ordering.
"""
from __future__ import annotations

from datetime import datetime
import json
import math

from .._worker_graph_rows import bad
from .original_cells import scalar
from .original_compression import _marker as original_marker, _order, _trusted

MARKERS = frozenset(('_branched_from', '_delegate_from', '_reset_from', '_chat_adopted'))
PROVENANCE = 'aurora_projection_not_source_original'
BASE = 'runtime/sessions/original-cells/'


class TypedListingRow(dict):
    """A projection, deliberately not accepted by original-cell decoders."""


def marker(row, key):
    if isinstance(row, TypedListingRow):
        # Observe both independent marker locations without inventing config.
        value = row['model_config'].get(key)
        return value if value is not None else row['legacy_lineage_markers'].get(key)
    return original_marker(row, key)


def metadata(item, fields):
    if (item['provenance'] != PROVENANCE or item['exact_originals_available'] is not False
            or type(item['session']) is not dict
            or item['session'].keys() != fields | {'model_config_keys', 'legacy_lineage_markers'}):
        raise bad()
    row = TypedListingRow(item['session'])
    config, keys, legacy = row['model_config'], row['model_config_keys'], row['legacy_lineage_markers']
    if (row['source_row_order'] is not None or type(config) is not dict or not config.keys() <= MARKERS
            or any(v is None for v in config.values()) or type(legacy) is not dict
            or not legacy.keys() <= MARKERS or any(v is None for v in legacy.values())
            or type(keys) is not list or any(type(k) is not str for k in keys)
            or keys != sorted(set(keys)) or not config.keys() <= set(keys)):
        raise bad()
    for key in fields - {'source_row_order', 'model_config', 'message_count',
                         'archived', 'pinned', 'hidden', 'started_at', 'ended_at', 'last_activity_at'}:
        value = row[key]
        if value is not None and type(value) is not str:
            raise bad()
    if type(row['message_count']) is not int or row['message_count'] < 0:
        raise bad()
    if any(type(row[k]) is not bool for k in ('archived', 'pinned', 'hidden')):
        raise bad()
    for key in ('started_at', 'ended_at', 'last_activity_at'):
        if row[key] is not None and (type(row[key]) not in (int, float) or not math.isfinite(row[key])):
            raise bad()
    return row


def epoch(value):
    if value is None:
        return None
    if type(value) in (int, float):
        return value
    if type(value) is not str:
        raise bad()
    try:
        stamp = datetime.fromisoformat(value)
        if stamp.tzinfo is None:
            raise bad()
        return stamp.timestamp()
    except (ValueError, OverflowError) as exc:
        raise bad() from exc


def record(client, sid):
    value = client.call(BASE + 'read', session_id=sid)
    if (type(value) is not dict or value.keys() != {'representation', 'provenance',
            'exact_originals_available', 'session', 'messages_endpoint'}
            or value['representation'] != 'typed_legacy' or value['provenance'] != PROVENANCE
            or value['exact_originals_available'] is not False
            or value['messages_endpoint'] != '/v1/coordination/' + BASE + 'messages/read'
            or type(value['session']) is not dict or value['session'].get('id') != sid):
        raise bad()
    source = value['session']
    if (source.get('coordination_install_id') != client.owner.install_id
            or source.get('coordination_profile_home') != client.owner.profile_home
            or type(source.get('metadata')) is not dict):
        raise bad()
    # Rich typed fields are a selected-target projection, not an original record.
    row = dict(source['metadata'])
    row.update({k: v for k, v in source.items() if k != 'metadata'})
    # The shared listing/unread reducer consumes epoch watermarks, while CP's
    # typed session columns serialize timestamptz values as ISO text.
    for key in ('started_at', 'ended_at', 'last_activity_at', 'last_read_at'):
        row[key] = epoch(row.get(key))
    row['source_row_order'] = None
    # Retain the bounded predicate observations without merging legacy markers.
    row['model_config'] = source['metadata'].get('model_config')
    return row, {}


def messages(client, sid, preview_fields):
    result, after, seen = [], 0, set()
    while True:
        value = client.call(BASE + 'messages/read', session_id=sid, limit=100, after=after)
        if type(value) is not dict or value.keys() != {'messages', 'next_cursor'}:
            raise bad()
        page, cursor = value['messages'], value['next_cursor']
        if type(page) is not list or len(page) > 100:
            raise bad()
        previous = after
        for item in page:
            if (type(item) is not dict or item.keys() != {'id', 'representation', 'message'}
                    or type(item['id']) is not int or not previous < item['id'] < 2**63):
                raise bad()
            previous = item['id']
            raw = item['message']
            if item['representation'] == 'original':
                if type(raw) is not dict or not preview_fields <= raw.keys():
                    raise bad()
                row = {k: scalar(raw[k]) for k in preview_fields}
            elif item['representation'] == 'typed':
                row = message(raw, item['id'])
            else:
                raise bad()
            if row['session_id'] != sid:
                raise bad()
            result.append(row)
        if cursor is None:
            return result
        if type(cursor) is not int or not page or cursor != previous or cursor in seen:
            raise bad()
        seen.add(cursor)
        after = cursor


def message(raw, transport_id):
    fields = {'id', 'message_uid', 'session_id', 'role', 'content', 'tool_call_id',
              'tool_calls', 'tool_name', 'created_at', 'token_count', 'metadata'}
    if type(raw) is not dict or raw.keys() != fields or raw['id'] != transport_id or type(raw['metadata']) is not dict:
        raise bad()
    meta = raw['metadata']
    # These are display observations, not a synthetic source message record.
    return dict(id=transport_id, session_id=raw['session_id'], role=raw['role'], content=raw['content'],
        timestamp=epoch(raw['created_at']), active=meta.get('active', 1), compacted=meta.get('compacted', 0),
        _compressed_summary=meta.get('_compressed_summary', 0), display_kind=meta.get('display_kind'),
        display_metadata=json.dumps(meta['display_metadata']) if isinstance(meta.get('display_metadata'), dict)
            else meta.get('display_metadata'), display_identity=meta.get('display_identity'),
        display_order=meta.get('display_order'), tool_calls=json.dumps(raw['tool_calls']) if isinstance(raw['tool_calls'], list)
            else raw['tool_calls'])


def fork(row, *, include_reset=False):
    if row['source'] == 'tool':
        return True
    keys = ('_branched_from', '_delegate_from', '_reset_from') if include_reset else ('_branched_from', '_delegate_from')
    values = [location.get(k) for location in (row['model_config'], row['legacy_lineage_markers']) for k in keys]
    parent = row['parent_session_id']
    return parent in values if parent else any(value is not None for value in values)


class ObservationalCompression:
    """Mixed parent observations, with no validate/adoption method."""

    def __init__(self, rows, activity):
        self.rows, self.activity = rows, activity

    def step(self, sid):
        parent = self.rows.get(sid)
        if parent is None or parent['end_reason'] != 'compression':
            return None
        def worker(row):
            return ((row['source'] == 'subagent' or row['created_source'] == 'subagent'
                    or marker(row, '_delegate_from') not in (None, ''))
                    and marker(row, '_chat_adopted') is None)
        candidates = []
        for row in self.rows.values():
            if (row['parent_session_id'] != sid or row['source'] == 'tool'
                    or any(marker(row, k) is not None for k in ('_branched_from', '_delegate_from', '_reset_from'))):
                continue
            if (not worker(parent) and row['created_source'] == 'subagent'
                    and marker(row, '_chat_adopted') is None):
                continue
            active = [v for v in (row['last_activity_at'], self.activity.get(row['id'])) if _trusted(v)]
            stamp = max(active) if active else row['started_at'] if _trusted(row['started_at']) else None
            priority = 2 if row['end_reason'] == 'compression' else 1 if row['ended_at'] is None else 0
            candidates.append((priority, _order(stamp), _order(row['started_at']), row['id']))
        return max(candidates)[-1] if candidates else None

    def lineages(self):
        # Receipt semantics are unavailable in mixed scopes. Expose only actual
        # backward parent edges, stopping at explicit forks and missing parents.
        for sid in self.rows:
            chain, current = [], sid
            while current in self.rows and current not in chain:
                chain.append(current)
                row = self.rows[current]
                parent = self.rows.get(row['parent_session_id'])
                if (parent is None or parent['end_reason'] not in ('compression', 'session_reset')
                        or row['source'] == 'tool'
                        or any(marker(row, k) is not None for k in ('_branched_from', '_delegate_from'))):
                    break
                current = parent['id']
            if len(chain) > 1:
                yield list(reversed(chain))
