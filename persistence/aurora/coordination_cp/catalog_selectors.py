"""Original gateway and keyed catalogue selectors over a single owned cut.

These readers do not infer ownership from labels, hydrate tools, allocate an
agent epoch, open SQLite or turn an unknown CP result into an empty listing.
"""
from __future__ import annotations

import json
import re

from ...conversation.sessions import SessionRecencyEntry
from ...core.errors import AuthorityRefusal
from ...core.identity import SessionId
from persistence.conversation.session_records import session_record
from .._worker_graph_rows import bad
from .json_extract import extract
from .original_cells import scalar
from .original_compression import _order, _trusted
from .session_hydration import HydratedSessionRecords, _key


def _index(token):
    token = token.lstrip('0') or '0'
    return int(token) if len(token) <= 10 else 2**63


def _path(key):
    # This is a lazy path walk: JSON1 never parses a suffix after an absent
    # member. In particular 'missing[' is not an error on an empty object.
    path, pos = ('.' + key).split('\x00', 1)[0], 0
    while pos < len(path):
        if path[pos] == '.':
            pos += 1
            if pos < len(path) and path[pos] == '"':
                try:
                    label, end = json.JSONDecoder().raw_decode(path[pos:])
                except ValueError as exc:
                    raise bad() from exc
                pos += end
            else:
                end = pos
                while end < len(path) and path[end] not in '.[':
                    end += 1
                label, pos = path[pos:end], end
                if not label:
                    raise bad()
            yield 'key', label
        elif path[pos] == '[':
            yield 'array', None
            match = re.match(r'\[(?:([0-9]+)|#(?:-([0-9]+))?)\]', path[pos:])
            if match is None:
                raise bad()
            if match[1] is not None:
                yield 'index', _index(match[1])
            else:
                yield 'tail', _index(match[2]) if match[2] is not None else 0
            pos += match.end()
        else:
            raise bad()


def _elements(raw):
    # The caller already validated the document. Split only the array's own
    # commas, retaining nested raw tokens without a recursive Python JSON tree.
    depth, quoted, escaped, start = 0, False, False, 1
    for index, char in enumerate(raw[1:-1], 1):
        if quoted:
            if escaped:
                escaped = False
            elif char == '\\':
                escaped = True
            elif char == '"':
                quoted = False
        elif char == '"':
            quoted = True
        elif char in '[{':
            depth += 1
        elif char in ']}':
            depth -= 1
        elif char == ',' and depth == 0:
            yield raw[start:index].strip()
            start = index + 1
    if raw[start:-1].strip():
        yield raw[start:-1].strip()


def _has(raw, key):
    from .json_records import document
    if isinstance(raw, bytes):
        raw = raw.decode('utf-8', errors='surrogateescape')
    try:
        # The safe source SQL replaces invalid JSON with json_object(). Keep
        # tokens rather than a recursive dict: valid depth-1000 and enormous
        # numeric values must not silently lose a present marker.
        extract(raw, '', strict=True)
        value = raw.split('\x00', 1)[0].strip()
    except (TypeError, ValueError):
        value = '{}'
    for kind, part in _path(key):
        if kind == 'array':
            if not value.startswith('['):
                return False
            continue
        if kind == 'key':
            if not value.startswith('{'):
                return False
            _, fields = document(value)
            selected = next((field.value for field in fields if field.key.split('\x00', 1)[0] == part.split('\x00', 1)[0]), None)
            if selected is None:
                return False
            value = selected
        else:
            if not value.startswith('['):
                return False
            items = list(_elements(value))
            index = len(items) - part if kind == 'tail' else part
            if not 0 <= index < len(items):
                return False
            value = items[index]
    return value != 'null'


def _lower(value):
    # SQLite LOWER performs ASCII-only folding and casts BLOB to text.
    if isinstance(value, bytes):
        value = value.decode('utf-8', errors='surrogateescape')
    if not isinstance(value, str):
        value = str(value)
    return value.translate(str.maketrans('ABCDEFGHIJKLMNOPQRSTUVWXYZ', 'abcdefghijklmnopqrstuvwxyz'))


class CatalogSelectors:
    def __init__(self, ctx):
        self.cut = HydratedSessionRecords(ctx)
        self.rows = self.cut.rows
        self.activity = {}
        for message in self.cut.messages:
            if (type(message) is not dict or message.keys() != {'session_id', 'timestamp'}
                    or type(message['session_id']) is not str):
                raise bad()
            value = scalar(message['timestamp'])
            if _trusted(value):
                sid = message['session_id']
                self.activity[sid] = max(value, self.activity.get(sid, value))

    def last_active(self, session_id):
        row = self.rows.get(session_id)
        if row is None:
            return None
        values = [v for v in (row['last_activity_at'], self.activity.get(session_id)) if _trusted(v)]
        return max(values) if values else row['started_at'] if _trusted(row['started_at']) else None

    def keyed(self, key, limit=None):
        rows = sorted(self.rows.values(), key=lambda row: _order(row['started_at']), reverse=True)
        ids = [SessionId(row['id']) for row in rows
               if (limit is None or row['end_reason'] != 'compression') and _has(row['model_config'], key)]
        return tuple(ids if limit is None else ids[:int(limit)]) if limit is None or limit > 0 else ()

    def gateway(self, platform, active_only):
        newest = {}
        for row in self.rows.values():
            key = _key(row['session_key'])
            start = row['started_at']
            if key is not None and start is not None:
                newest[key] = max((start, newest.get(key, start)), key=_order)
        selected = [row for row in self.rows.values() if row['session_key'] is not None
                    and row['started_at'] is not None and row['started_at'] == newest.get(_key(row['session_key']))
                    and (not platform or row['source'] is not None and _lower(row['source']) == _lower(platform))
                    and (not active_only or row['ended_at'] is None)]
        selected.sort(key=lambda row: _order(self.last_active(row['id'])), reverse=True)
        result = []
        for original in selected:
            row = dict(original)
            body = self.cut.prompts.get(_key(row['system_prompt_hash']))
            if body is not None:
                row['system_prompt'] = body
            # The original gateway JOIN resolves the system prompt, NOT tools.
            try:
                result.append(SessionRecencyEntry(session=session_record(row), last_active=self.last_active(row['id'])))
            except (TypeError, ValueError, OverflowError, RecursionError) as exc:
                if isinstance(exc, AuthorityRefusal):
                    raise
                raise bad() from exc
        return tuple(result)
