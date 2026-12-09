"""Filtered physical session counts over one original owner/readiness cut.

These predicates deliberately differ from compression-tip and rich-record
conversion: JSON1 first labels, original scalar comparisons and raw receipts
are retained. No SQL engine, projected catalogue or second request participates.
"""
from __future__ import annotations

import json
from collections import Counter

from ...conversation.sessions import SessionCountQuery
from persistence.conversation.continuation import _RESET_END_REASONS
from .._worker_graph_rows import bad
from .json_extract import extract
from .original_compression import _order
from .session_hydration import HydratedSessionRecords
from .typed_listing import TypedListingRow, marker as observed_marker

_POLICY = 'gateway.local_policy.v1:'


def _ge(left, right):
    # NULL makes an SQL comparison unknown, not true. Original INTEGER/REAL
    # columns retain non-numeric TEXT/BLOB cells, ordered above numeric bounds.
    return left is not None and right is not None and _order(left) >= _order(right)


def _marker(row, field):
    if isinstance(row, TypedListingRow):
        return observed_marker(row, field)
    raw = row['model_config']
    try:
        if isinstance(raw, bytes):
            raw = raw.decode('utf-8', errors='surrogateescape')
        return extract(raw, field, strict=True)
    except (TypeError, ValueError):
        return None


def _like_chars(raw):
    # SQLite's public-domain sqlite3Utf8Read semantics: consume the complete
    # continuation run, not Python's one replacement per invalid byte. Integer
    # codepoints also retain non-Unicode values without fabricating a character.
    chars, pos = [], 0
    while pos < len(raw) and raw[pos] != 0:
        code = raw[pos]
        pos += 1
        if code >= 0xc0:
            mask = 0x1f if code < 0xe0 else 0x0f if code < 0xf0 else 7 if code < 0xf8 else 3 if code < 0xfc else 1 if code < 0xfe else 0
            code &= mask
            while pos < len(raw) and raw[pos] & 0xc0 == 0x80:
                # SQLite accumulates into an unsigned 32-bit integer even
                # for malformed sequences with more than three continuations.
                code = ((code << 6) + (raw[pos] & 0x3f)) & 0xffffffff
                pos += 1
            if code < 0x80 or 0xd800 <= code <= 0xdfff or code & 0xfffffffe == 0xfffe:
                code = 0xfffd
        chars.append(code + 32 if 65 <= code <= 90 else code)
    return chars


def _cwd(value, requested):
    prefix = requested.rstrip('/\\') or requested
    if value == prefix:
        return True
    # The source SQLite build casts JSON/text BLOBs for LIKE, not for equality.
    # ASCII-only case folding and NUL termination differ from the equality arm;
    # escaped %, _ and backslash are literal path characters.
    if isinstance(value, str):
        value = value.encode('utf-8')
    if not isinstance(value, bytes):
        return False
    candidate = _like_chars(value)
    needle = _like_chars(prefix.encode('utf-8'))
    return (candidate == needle if '\x00' in prefix else
            candidate[:len(needle)+1] in (needle+[47], needle+[92]))


class CatalogCounts:
    def __init__(self, ctx):
        cut = HydratedSessionRecords(ctx)
        self.rows = cut.rows
        self.receipts = {}
        for row in cut.receipts:
            if (type(row) is not dict or row.keys() != {'key', 'value'}
                    or type(row['key']) is not str or row['key'] in self.receipts
                    or row['value'] is not None and type(row['value']) is not str):
                raise bad()
            self.receipts[row['key']] = row['value']

    def _reset(self, row):
        if _marker(row, '_reset_from') is not None:
            return True
        parent = self.rows.get(row['parent_session_id'])
        return (parent is not None and parent['end_reason'] in _RESET_END_REASONS
                and row['session_key'] is not None and row['session_key'] != ''
                and row['session_key'] == parent['session_key'])

    def _listable(self, row):
        parent = self.rows.get(row['parent_session_id'])
        branch = (_marker(row, '_branched_from') is not None
                  or parent is not None and parent['end_reason'] == 'branched'
                  and _ge(row['started_at'], parent['ended_at']))
        return row['parent_session_id'] is None or branch or self._reset(row)

    def _superseded(self):
        superseded = set()
        for key, raw in self.receipts.items():
            if not key.split('\x00', 1)[0].startswith(_POLICY):
                continue
            try:
                # Indexed predicate uses JSON1's FIRST label and strict validity;
                # the original Python body subsequently uses the LAST label.
                extract(raw, 'lineage', strict=True)
                first_doc = json.loads(raw.split('\x00', 1)[0], object_pairs_hook=lambda pairs: dict(reversed(pairs)))
                first = first_doc.get('lineage') if isinstance(first_doc, dict) else None
                if not isinstance(first, list) or len(first) <= 1:
                    continue
            except (TypeError, ValueError):
                continue
            try:
                receipt = json.loads(raw)
                owner, lineage = receipt.get('session_id'), receipt.get('lineage')
                if not isinstance(owner, str) or not all(isinstance(sid, str) for sid in lineage):
                    continue
            except (TypeError, ValueError, AttributeError) as exc:
                raise bad() from exc
            if not lineage:
                raise bad()
            starts = [sid for i, sid in enumerate(lineage) if i == 0
                      or self.rows.get(lineage[i-1], {}).get('end_reason') == 'session_reset']
            superseded.update(starts[:-1])
        return superseded

    def _floor(self, row, minimum):
        pending, seen = [row['id']], set()
        while pending:
            sid = pending.pop()
            if sid in seen:
                continue
            seen.add(sid)
            current = self.rows[sid]
            if _ge(current['message_count'], minimum):
                return True
            if current['end_reason'] != 'compression':
                continue
            pending.extend(child['id'] for child in self.rows.values()
                           if child['parent_session_id'] == sid and child['source'] != 'tool'
                           and _marker(child, '_branched_from') is None
                           and _marker(child, '_delegate_from') is None and not self._reset(child))
        return False

    def _selected(self, query):
        superseded = self._superseded() if query.exclude_children else set()
        for row in self.rows.values():
            if query.exclude_children:
                delegated = _marker(row, '_delegate_from') is not None
                if not ((self._listable(row) or delegated) if query.include_subagents
                        else (self._listable(row) and not delegated)) or row['id'] in superseded:
                    continue
            if query.sources:
                # The local-surface restriction exists ONLY with an include-source
                # predicate. With nonempty surfaces the source SQL's local arm is
                # added even when 'local' is absent from the supplied labels.
                surfaces = query.local_created_sources
                if surfaces:
                    matched = (row['source'] in [s for s in query.sources if s != 'local']
                               or row['source'] == 'local' and row['created_source'] in surfaces)
                else:
                    matched = row['source'] in query.sources
                if not matched:
                    continue
            if query.exclude_sources and (row['source'] is None or row['source'] in query.exclude_sources):
                continue
            if query.cwd_prefix and not _cwd(row['cwd'], query.cwd_prefix):
                continue
            if query.min_message_count > 0 and not self._floor(row, query.min_message_count):
                continue
            if query.archived_only:
                if row['archived'] != 1:
                    continue
            elif not query.include_archived and row['archived'] != 0:
                continue
            yield row

    def count(self, query):
        return sum(1 for _ in self._selected(query))

    def by_source(self, *, include_archived=False, archived_only=False, exclude_children=False):
        counts = Counter()
        for row in self._selected(SessionCountQuery(include_archived=include_archived,
                archived_only=archived_only, exclude_children=exclude_children)):
            source = row['source']
            counts['cli' if source is None or source == '' else source] += 1
        # SQLite's sorter reverses the GROUP BY key order for equal descending
        # counts. Keep raw groups separate until the original final str() cast.
        ordered = sorted(counts, key=lambda source: (counts[source], _order(source)), reverse=True)
        return {str(source): counts[source] for source in ordered}
