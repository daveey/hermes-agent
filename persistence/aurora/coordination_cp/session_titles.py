"""Original title-family reducers over one physically owned catalogue cut.

Exact title equality and escaped LIKE are intentionally different predicates.
Rich title lookup resolves only the system prompt, not the tool-pin reference.
"""
from __future__ import annotations

import re

from ...conversation.sessions import CANONICAL_BOT_CHAT_TITLE, TitleSource
from ...core.identity import SessionId
from ...sqlite.conversation._store.compression import _walk_compression_chain
from ...sqlite.conversation._store.titles import bot_chat_title_released
from .._worker_graph_rows import bad
from .catalog_counts import _like_chars
from .original_cells import scalar
from .original_compression import CompressionCut, _COLUMNS, _order
from .session_hydration import HydratedSessionRecords
from .subagent_rows import text_affinity

_NUMBER = re.compile(r'^(.*?) #(\d+)$')


def _equal(stored, argument):
    return stored is not None and argument is not None and stored == text_affinity(argument)


def _numbered(stored, base):
    # The only SQL wildcard is the appended '%'; base wildcards are escaped.
    # LIKE ignores bytes after NUL, but exact title equality never does.
    if isinstance(stored, str):
        stored = stored.encode('utf-8')
    if not isinstance(stored, bytes):
        return False
    candidate = _like_chars(stored)
    pattern = _like_chars((base + ' #%').encode('utf-8'))
    return candidate == pattern if '\x00' in base else candidate[:len(pattern)-1] == pattern[:-1]


class SessionTitles:
    def __init__(self, ctx, *, title_catalog=False):
        self.cut = HydratedSessionRecords(ctx, title_catalog=title_catalog)
        self.rows = self.cut.rows

    def _tip(self, sid):
        messages = []
        for row in self.cut.messages:
            if type(row) is not dict or row.keys() != {'session_id', 'timestamp'}:
                raise bad()
            messages.append(dict(session_id=row['session_id'], timestamp=scalar(row['timestamp'])))
        cut = CompressionCut(
            [{key: row[key] for key in _COLUMNS} for row in self.rows.values()], messages)
        def step(current):
            child = cut.step(current)
            return {'id': child} if child is not None else None
        chain = _walk_compression_chain(sid, step)
        return chain[-1] if chain else sid

    def _held(self, title):
        row = next((row for row in self.rows.values() if _equal(row['title'], title)), None)
        if row is not None and title == CANONICAL_BOT_CHAT_TITLE and row['archived']:
            # A partial original catalogue cannot prove retirement of a mixed
            # lineage. Refuse rather than release a title held by a typed tip.
            if self.cut.excluded_typed_legacy:
                raise bad()
            tip = self.rows.get(self._tip(row['id']), row)
            if bot_chat_title_released(row['archived'], row['auto_archived'], tip['end_reason']):
                return None
        return row

    def get(self, title):
        row = self._held(title)
        return self.cut.get(row['id'], resolve_tools=False) if row is not None else None

    def resolve(self, title):
        exact = self._held(title)
        if title == CANONICAL_BOT_CHAT_TITLE:
            return SessionId(exact['id']) if exact is not None and exact['id'] else None
        numbered = [row for row in self.rows.values() if _numbered(row['title'], title)]
        # Stable ordering retains source rowid ties, never lexical id or suffix.
        numbered.sort(key=lambda row: _order(row['started_at']), reverse=True)
        found = numbered[0] if numbered else exact
        return SessionId(found['id']) if found is not None and found['id'] else None

    def next(self, title):
        match = _NUMBER.match(title)
        base = match[1] if match else title
        selected = [row['title'] for row in self.rows.values()
                    if _equal(row['title'], base) or _numbered(row['title'], base)]
        if not selected:
            return base
        numbers = [int(match[2]) for title in selected if (match := _NUMBER.match(title))]
        return f'{base} #{max([1, *numbers]) + 1}'

    def holder(self, title, excluding):
        row = next((row for row in self.rows.values() if _equal(row['title'], title)
                    and excluding is not None and row['id'] != text_affinity(excluding)), None)
        return SessionId(row['id']) if row is not None else None


def scalar_title(rows, sid, *, source=False):
    row = rows.get(sid)
    if row is None or source and row['title'] is None:
        return None
    return {item.value: item for item in TitleSource}.get(row['title_source']) if source else row['title']