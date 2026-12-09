"""Original session identity/lineage reads from paginated physical metadata.

Never use profile labels, cached projected lineage, or full message corpora.
Pages are independent read-only observations, not mutation/adoption authority.
Forward compression and display resume deliberately use different predicates.
"""
from __future__ import annotations

from ...conversation.sessions import DeclaredScopeIdentity
from ...core.errors import PermanentStoreError
from ...core.identity import SessionId
from persistence.conversation.continuation import _walk_compression_chain
from persistence.conversation.continuation import _is_explicit_fork_child_row
from persistence.conversation.model_config import _parse_model_config
from persistence.conversation.continuation import _RESET_END_REASONS
from .._base import Context
from .original_compression import _order
from .catalog_counts import _marker
from .listing_observation import ListingObservation
from . import typed_listing

_ASCII_LOWER = str.maketrans('ABCDEFGHIJKLMNOPQRSTUVWXYZ', 'abcdefghijklmnopqrstuvwxyz')


class SessionIdentity:
    def __init__(self, ctx: Context, session_id: str) -> None:
        if ctx.coordination_owner is None:
            raise PermanentStoreError('Physical session identity requires the existing owner')
        self.observation = ListingObservation(ctx)
        self.rows = self.observation.sessions

    def owns(self, session_id: str) -> bool:
        return session_id in self.rows

    def resolve(self, prefix: str) -> SessionId | None:
        if prefix in self.rows:
            return SessionId(prefix)
        # The original escaped LIKE is ASCII-insensitive and NUL-terminated;
        # an embedded NUL also removes the appended '%' wildcard.
        needle = prefix.split('\x00', 1)[0].translate(_ASCII_LOWER)
        matches = []
        for sid in self.rows:
            candidate = sid.split('\x00', 1)[0].translate(_ASCII_LOWER)
            if (candidate == needle if '\x00' in prefix else candidate.startswith(needle)):
                matches.append(sid)
                if len(matches) == 2:
                    return None
        return SessionId(matches[0]) if matches else None

    def fork(self, session_id: str, *, include_reset: bool = False) -> bool:
        row = self.rows.get(session_id)
        if isinstance(row, typed_listing.TypedListingRow):
            return typed_listing.fork(row, include_reset=include_reset)
        # This existing helper only inspects detached row values; holder is
        # unused. In particular it retains Python's LAST duplicate JSON key.
        return bool(row and _is_explicit_fork_child_row(None, row, include_reset=include_reset))

    def declared(self, session_id: str) -> DeclaredScopeIdentity:
        row = self.rows.get(session_id)
        return DeclaredScopeIdentity(is_fork_child=self.fork(session_id),
            source=str(row['source'] or '').strip() if row is not None else '')

    def resume(self, session_id: str) -> tuple[SessionId, ...]:
        chain = [SessionId(session_id)]
        if not session_id:
            return tuple(chain)
        current = self.rows.get(session_id)
        seen = {session_id}
        while current is not None and len(chain) < 100:
            parent_id = current['parent_session_id']
            if not parent_id or parent_id in seen or self.fork(current['id'], include_reset=True):
                break
            parent = self.rows.get(parent_id)
            if parent is None or parent['end_reason'] != 'compression':
                break
            seen.add(parent_id)
            chain.append(SessionId(parent_id))
            current = parent
        return tuple(reversed(chain))

    def kanban_owned(self, session_id: str) -> bool:
        return any(row is not None and (row['source'] == 'kanban' or row['created_source'] == 'kanban')
                   for row in (self.rows.get(sid) for sid in self.resume(session_id)))

    def chain(self, session_id: str) -> tuple[SessionId, ...]:
        def step(sid):
            child = self.observation.cut.step(sid)
            return {'id': child} if child is not None else None
        return tuple(SessionId(sid) for sid in _walk_compression_chain(session_id, step))

    def tip(self, session_id: str) -> SessionId:
        chain = self.chain(session_id)
        return chain[-1] if chain else SessionId(session_id)

    def compression_child(self, child) -> bool:
        parent_id = child.get('parent_session_id')
        if not parent_id or _is_explicit_fork_child_row(None, child, include_reset=True):
            return False
        parent = self.rows.get(parent_id)
        return parent is not None and parent['end_reason'] == 'compression'

    def conversation_root(self, session_id: str) -> SessionId:
        if not session_id:
            return SessionId(session_id)
        chain, current = [], session_id
        while current and current not in chain and len(chain) < 100:
            chain.append(current)
            row = self.rows.get(current)
            if row is None:
                break
            current = row['parent_session_id']
        return SessionId(chain[-1] if chain else session_id)

    def tool_root(self, session_id: str) -> SessionId:
        row, seen = self.rows.get(session_id), {session_id}
        while row is not None and row['source'] == 'tool' and row['parent_session_id'] not in seen:
            parent = self.rows.get(row['parent_session_id'])
            if (parent is None or parent['source'] != 'tool'
                    or not self.compression_child({**row, 'source': None})):
                break
            seen.add(parent['id'])
            row = parent
        return SessionId(row['id'] if row is not None else session_id)

    def delegated(self, session_id: str) -> tuple[SessionId, ...]:
        row = self.rows.get(session_id)
        config = _parse_model_config(row['model_config']) if row is not None else {}
        return self.resume(session_id) if config.get('_delegate_from') else (SessionId(session_id),)

    def resume_target(self, session_id: str) -> SessionId:
        if not session_id:
            return SessionId(session_id)
        start = self.tip(session_id)
        current, seen, best = start, {start}, None
        for _ in range(32):
            if current in self.observation.message_sessions:
                best = current
            candidates = []
            for child in self.rows.values():
                if (child['parent_session_id'] != current or child['source'] == 'tool'
                        or any(_marker(child, key) is not None for key in
                               ('_branched_from', '_delegate_from', '_reset_from'))):
                    continue
                parent = self.rows.get(child['parent_session_id'])
                if (parent is not None and parent['end_reason'] in _RESET_END_REASONS
                        and child['session_key'] is not None and child['session_key'] != ''
                        and child['session_key'] == parent['session_key']):
                    continue
                candidates.append(child)
            child = max(candidates, key=lambda row: (_order(row['started_at']), row['id']), default=None)
            if child is None or not child['id'] or child['id'] in seen:
                break
            current = SessionId(child['id'])
            seen.add(current)
        return best if best is not None else start
