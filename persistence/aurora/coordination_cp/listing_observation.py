"""Bounded original listing observations, never adoption/mutation cuts.

Pages are independent owner-fenced observations, not an exported snapshot.
Only selected sessions fetch rich records, prompts and preview messages.
"""
from __future__ import annotations

from ...core.errors import PermanentStoreError
from .._worker_graph_rows import bad
from .original_cells import scalar
from .original_compression import CompressionCut, _COLUMNS, _trusted
from .transaction import CoordinationClient
from . import typed_listing

PATH = 'runtime/sessions/listing/v1/'
METADATA = frozenset(('source_row_order id parent_session_id source created_source session_key '
    'end_reason model_config started_at ended_at last_activity_at message_count title cwd '
    'git_repo_root git_branch model archived pinned hidden profile_name').split())
PREVIEW = frozenset(('id session_id role content timestamp active compacted _compressed_summary '
    'display_kind display_metadata display_identity display_order tool_calls').split())


def _object(value, keys):
    if type(value) is not dict or value.keys() != keys:
        raise bad()
    return value


def _version(value, keys, version=1):
    _object(value, keys | {'version'})
    if type(value['version']) is not int or value['version'] != version:
        raise bad()
    return value


def _cells(value, keys):
    return {key: scalar(cell) for key, cell in _object(value, keys).items()}


def _integer(value):
    return type(value) is int and -(2**63) <= value < 2**63


def pages(client, route, label, *, after=None, **args):
    """Follow even empty filtered pages; refuse replay/non-progress cursors."""
    seen = set()
    while True:
        metadata = route == 'metadata/page'
        path = 'runtime/sessions/listing/v2/' if metadata else PATH
        # Metadata's deployed v2 contract admits 1000 bounded rows. Keep body-
        # bearing message/receipt pages at 100; small metadata pages multiply
        # owner-fenced SQL/HTTP setup on every cold sidebar read.
        limit = 1000 if metadata else 100
        value = _version(client.call(path + route, limit=limit, after=after, **args),
                         {label, 'next_cursor'}, 2 if metadata else 1)
        rows, cursor = value[label], value['next_cursor']
        if type(rows) is not list or len(rows) > limit:
            raise bad()
        if cursor is not None:
            if route == 'metadata/page':
                if type(cursor) is not str or not cursor:
                    raise bad()
            elif not _integer(cursor):
                raise bad()
            if route in ('metadata/page', 'messages/page'):
                if not rows:
                    raise bad()
                last = _object(rows[-1], {'representation', 'provenance', 'exact_originals_available', 'session', 'activity'}
                    if route == 'metadata/page' else {'cursor', 'representation', 'message'})
                expected = (last['session']['id'] if last['representation'] == 'typed_legacy'
                    else _cells(last['session'], METADATA)['id']) if metadata else last['cursor']
                if cursor != expected:
                    raise bad()
            if cursor == after or cursor in seen:
                raise bad()
            if route != 'metadata/page' and after is not None and cursor <= after:
                raise bad()
            seen.add(cursor)
        yield rows
        if cursor is None:
            return
        after = cursor


class ListingObservation:
    def __init__(self, ctx):
        if ctx.coordination_owner is None:
            raise PermanentStoreError('Physical listing requires the existing owner')
        self.client = CoordinationClient(ctx.transport, ctx.coordination_owner)
        rows, orders, activity, presence = {}, set(), {}, set()
        self.typed = set()
        for page in pages(self.client, 'metadata/page', 'sessions'):
            for item in page:
                _object(item, {'representation', 'provenance', 'exact_originals_available', 'session', 'activity'})
                typed = item['representation'] == 'typed_legacy'
                if typed:
                    row = typed_listing.metadata(item, METADATA)
                elif (item['representation'] == 'original' and item['provenance'] == 'source_original'
                        and item['exact_originals_available'] is True):
                    row = _cells(item['session'], METADATA)
                else:
                    raise bad()
                sid, order = row['id'], row['source_row_order']
                if (type(sid) is not str or typed and not sid or sid in rows
                        or not typed and (not _integer(order) or order in orders)):
                    raise bad()
                if typed:
                    self.typed.add(sid)
                fact = _object(item['activity'], {'message_count', 'has_messages', 'trusted_message_at'})
                count, present = fact['message_count'], fact['has_messages']
                stamp = fact['trusted_message_at'] if typed else scalar(fact['trusted_message_at'])
                if (type(count) is not int or count < 0 or type(present) is not bool
                        or present != (count > 0) or stamp is not None and (not present or not _trusted(stamp))):
                    raise bad()
                if present:
                    presence.add(sid)
                if stamp is not None:
                    activity[sid] = stamp
                rows[sid] = row
                if not typed:
                    orders.add(order)
        # No source ordering is invented for typed rows. Original-only scopes
        # retain their historical source-stable tie ordering.
        self.rows = rows if self.typed else dict(sorted(rows.items(), key=lambda item: item[1]['source_row_order']))
        self.sessions = self.rows
        self.activity = activity
        self.message_sessions = frozenset(presence)
        self.cut = (typed_listing.ObservationalCompression(self.rows, activity) if self.typed else
            CompressionCut([{k: row[k] for k in _COLUMNS} for row in self.rows.values()],
                [dict(session_id=sid, timestamp=stamp) for sid, stamp in activity.items()]))
        self._records, self._messages = {}, {}
        self._receipts = None

    def _original_id(self, sid):
        # Metadata retains original IDs. Accept a physical address only when
        # its exact owner-qualified source is present in this observation;
        # never strip arbitrary prefixes or weaken returned-cell equality.
        if sid not in self.rows and type(sid) is str:
            prefix = self.client.owner.install_id + ':'
            original_id = sid.removeprefix(prefix)
            if sid.startswith(prefix) and original_id in self.rows:
                return original_id
        return sid

    def record(self, sid):
        from .session_records import _KEYS
        from .session_hydration import _prompts
        sid = self._original_id(sid)
        if sid not in self._records:
            if sid in self.typed:
                self._records[sid] = typed_listing.record(self.client, sid)
                return self._records[sid]
            value = _version(self.client.call(PATH + 'record/read', session_id=sid),
                             {'representation', 'session', 'prompts'})
            if value['representation'] != 'original':
                raise bad()
            row = None if value['session'] is None else _cells(value['session'], _KEYS)
            if row is not None and (row['id'] != sid or not _integer(row['source_row_order'])):
                raise bad()
            self._records[sid] = (row, _prompts(value['prompts']))
        return self._records[sid]

    def messages(self, sid):
        sid = self._original_id(sid)
        if sid not in self._messages:
            if sid in self.typed:
                self._messages[sid] = typed_listing.messages(self.client, sid, PREVIEW)
                return self._messages[sid]
            result, previous = [], 0
            for page in pages(self.client, 'messages/page', 'messages', after=0, session_id=sid):
                for item in page:
                    _object(item, {'cursor', 'representation', 'message'})
                    cursor = item['cursor']
                    if not _integer(cursor) or cursor <= previous or item['representation'] != 'original':
                        raise bad()
                    row = _cells(item['message'], PREVIEW)
                    if row['session_id'] != sid:
                        raise bad()
                    previous = cursor
                    result.append(row)
            self._messages[sid] = result
        return self._messages[sid]

    @property
    def receipts(self):
        if self._receipts is None:
            result, previous, keys = [], None, set()
            fields = {'source_row_order', 'key', 'first_lineage', 'first_entry_session_id',
                'first_policy_cron_job_id', 'body_valid', 'body_is_object', 'session_id', 'lineage'}
            for page in pages(self.client, 'receipts/page', 'receipts'):
                for item in page:
                    row = dict(_object(item, fields))
                    order, key = row['source_row_order'], row['key']
                    if (not _integer(order) or previous is not None and order <= previous
                            or type(key) is not str or not key.startswith('gateway.local_policy.v1:') or key in keys
                            or type(row['body_valid']) is not bool or type(row['body_is_object']) is not bool):
                        raise bad()
                    for field in ('first_entry_session_id', 'first_policy_cron_job_id'):
                        row[field] = scalar(row[field])
                    previous = order
                    keys.add(key)
                    result.append(row)
            self._receipts = result
        return self._receipts

    def lineages(self):
        if self.typed:
            yield from typed_listing.ObservationalCompression(self.rows, self.activity).lineages()
            return
        for fact in self.receipts:
            first = fact['first_lineage']
            if not isinstance(first, list) or len(first) <= 1:
                continue
            if not fact['body_valid'] or not fact['body_is_object']:
                raise bad()
            owner, lineage = fact['session_id'], fact['lineage']
            if not isinstance(owner, str):
                continue
            if not isinstance(lineage, (list, str, dict)):
                raise bad()
            if not all(isinstance(sid, str) for sid in lineage):
                continue
            if not lineage or isinstance(lineage, dict) and len(lineage) > 1:
                raise bad()
            yield lineage
