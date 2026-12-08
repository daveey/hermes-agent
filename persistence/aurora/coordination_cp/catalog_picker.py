"""Read-only picker enrichment from bounded original owner observations.

Only selected segments/replies fetch message pages. No index repair,
rich-record coercion or SQL execution participates in these consumers.
"""
from __future__ import annotations

from ...conversation.sessions import PickerFacts, PickerRoot, PickerSegment, SkillScaffoldedSession
from ...core.identity import SessionId
from ...sqlite.conversation._store.messages import _decode_content
from ...sqlite.conversation._store.stored_reads import _last_reply
from ...sqlite.conversation._store.rules import SKILL_SCAFFOLD_SQL_LIKE, AUTO_LOAD_SCAFFOLD_SQL_LIKE
from .catalog_counts import _cwd, _like_chars
from .catalog_selectors import _lower
from .original_compression import _order
from .catalog_listing import CatalogListing, _preview
from .transcript_pages import visible


class CatalogPicker:
    def __init__(self, ctx):
        self.listing = CatalogListing(ctx)

    def workspace(self, session_ids, workspace):
        prefix = workspace.rstrip('/\\') or workspace
        wanted = set(session_ids)
        return frozenset(SessionId(sid) for sid, row in self.listing.rows.items()
            if sid in wanted and (row['git_repo_root'] == prefix
                or row['git_repo_root'] in (None, '') and _cwd(row['cwd'], prefix)))

    def scaffolds(self, limit):
        limit = int(limit)
        prefixes = [_like_chars(pattern[:-1].encode('utf-8'))
                    for pattern in (SKILL_SCAFFOLD_SQL_LIKE, AUTO_LOAD_SCAFFOLD_SQL_LIKE)]
        first_by_sid = {}
        for message in (m for sid in self.listing.rows for m in self.listing.cut.messages(sid)):
            if message['role'] == 'user' and message['content'] is not None:
                sid = message['session_id']
                previous = first_by_sid.get(sid)
                order = (_order(message['timestamp']), message['id'])
                if previous is None or order < (_order(previous['timestamp']), previous['id']):
                    first_by_sid[sid] = message
        result = []
        for sid, row in sorted(self.listing.rows.items(), key=lambda pair: _order(pair[1]['started_at']), reverse=True):
            if row['title'] is None:
                continue
            first = first_by_sid.get(sid)
            if first is not None:
                candidate = _like_chars(_lower(first['content']).encode('utf-8', errors='surrogateescape'))
                if any(candidate[:len(prefix)] == prefix for prefix in prefixes):
                    result.append(SkillScaffoldedSession(session_id=SessionId(sid), title=row['title'], content=first['content']))
        return tuple(result if limit < 0 else result[:limit])

    def facts(self, root_ids, segment_ids, reply_ids):
        rows = self.listing.rows
        roots = {SessionId(sid): PickerRoot(cwd=rows[sid]['cwd'], git_repo_root=rows[sid]['git_repo_root'])
                 for sid in set(root_ids) if sid in rows}
        messages = [m for sid in set(segment_ids) | set(reply_ids) if sid in rows
                    for m in self.listing.cut.messages(sid)]
        segments = {SessionId(sid): PickerSegment(
            preview=_preview(messages, sid), git_branch=rows[sid]['git_branch'],
            pinned=bool(rows[sid]['pinned']), last_active=self.listing.selectors.last_active(sid))
            for sid in set(segment_ids) if sid in rows}
        replies = {}
        for sid in set(reply_ids):
            candidates = sorted((row for row in messages if row['session_id'] == sid
                and row['role'] == 'assistant' and (row['active'] == 1 or row['compacted'] == 1)
                and row['content'] is not None and row['content'] != ''
                and row['display_kind'] not in ('hidden', 'failed_turn') and visible(row)),
                key=lambda row: row['id'], reverse=True)[:8]
            replies[SessionId(sid)] = _last_reply(
                (_decode_content(row['content']), bool(row['_compressed_summary']), row['tool_calls'])
                for row in candidates)
        return PickerFacts(roots=roots, segments=segments, last_replies=replies)
