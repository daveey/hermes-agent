"""Physical transcript projections, never CP's label-scoped message projection.

The source envelope is one four-clock owner/readiness-fenced cut. Pure codecs
shared with the public SQLite repository do not execute SQL or hold a store.
No read failure is retried, replaced with absence, or sent to local storage.
"""
from __future__ import annotations

from ...conversation.messages import AnchoredView, AnchoredWindow, ResumeConversations, TranscriptView
from ...core.errors import AuthorityRefusal, PermanentStoreError


from .._runtime_physical import observation
from .original_cells import scalar
from .transcript import PATH, prepare
from .transaction import CoordinationClient
from persistence.conversation import continuation as continuation_rules
from persistence.conversation.transcript import records as record_rules, rows as row_rules


def lineage(sessions, session_id):
    # Resume is the target's VERIFIED ancestors, not compression root -> live
    # tip: a read of an old segment must never acquire its future descendants.
    current = sessions.get(session_id)
    if not current or continuation_rules._is_explicit_fork_child_row(None, current):
        return (session_id,)
    chain, seen = [session_id], {session_id}
    while len(chain) < 100:
        parent = sessions.get(current['parent_session_id'])
        if (parent is None or parent['end_reason'] != 'compression'
                or continuation_rules._is_explicit_fork_child_row(None, current, include_reset=True)
                or parent['id'] in seen):
            break
        chain.append(parent['id'])
        seen.add(parent['id'])
        current = parent
    return tuple(reversed(chain))


class TranscriptCut:
    def __init__(self, ctx, session_id):
        if ctx.coordination_owner is None:
            raise PermanentStoreError('Physical transcript reads require the existing owner')
        self.ctx = ctx
        epoch = observation(ctx)['epoch']
        if epoch is None:
            raise AuthorityRefusal('stale_epoch')
        fields = {'epoch': epoch}
        path = PATH + 'catalog/read'
        if session_id is not None:
            fields['session_id'] = session_id
            path = PATH + 'read'
        value = CoordinationClient(ctx.transport, ctx.coordination_owner).call(path, **fields)
        _, self.sessions = prepare(value)
        self.rows = [{key: scalar(cell) for key, cell in row.items()}
                     for row in value['source']['messages']]

    def selected(self, session_id, view, ancestors=False):
        ids = lineage(self.sessions, session_id) if ancestors else (session_id,)
        rows = [row for row in self.rows if row['session_id'] in ids]
        if view is TranscriptView.DISPLAY:
            # Include the removed identities in the SAME cut: a later removed
            # copy must hide its archived predecessor, never resurrect it.
            rows = [row for row in rows if row['active'] == 1 or row['compacted'] == 1
                    or row['active'] == 0 and row['compacted'] == 0]
            return row_rules._dedupe_display_generations(None, rows, drop_removed=True)
        if view is TranscriptView.ACTIVE:
            return [row for row in rows if row['active'] == 1]
        return rows

    @staticmethod
    def conversation_rows(rows, session_id, request):
        return record_rules._conversation(row_rules._rows_to_conversation(None, rows,
            session_id=session_id, include_ancestors=request.include_lineage,
            repair_alternation=request.repair_alternation,
            include_row_ids=request.include_row_ids,
            include_summary_markers=request.repair_alternation))

    def conversation(self, session_id, request):
        rows = self.selected(session_id, request.view, request.include_lineage)
        return self.conversation_rows(rows, session_id, request)

    def resume(self, session_id):
        from ...conversation.messages import ConversationRequest
        ids = lineage(self.sessions, session_id)
        rows = [row for row in self.rows if row['session_id'] in ids
                and (row['active'] == 1 or row['compacted'] == 1
                     or row['active'] == 0 and row['compacted'] == 0)]
        model = [row for row in rows if row['session_id'] == session_id
                 and row['active'] and row['role'] != 'session_meta']
        display = row_rules._dedupe_display_generations(None, rows, drop_removed=True)
        return ResumeConversations(
            model=self.conversation_rows(model, session_id, ConversationRequest(
                repair_alternation=True, include_row_ids=True)),
            display=self.conversation_rows(display, session_id, ConversationRequest(
                include_lineage=True, include_row_ids=True)))

    def display_segment(self, session_id, request):
        from .original_compression import _order
        target = [row for row in self.rows if row['session_id'] == session_id
                  and (row['active'] == 1 or row['compacted'] == 1)]
        missing = any(row['display_order'] is None or row['display_identity'] is None for row in target)
        if missing and not self.ctx.read_only:
            from .transcript_edit import run
            from .transcript_compact import _reconcile
            def reduce(state):
                _reconcile(state, session_id)
                cut = TranscriptCut.__new__(TranscriptCut)
                cut.ctx, cut.sessions, cut.rows = self.ctx, state.sessions, state.messages
                return cut.display_segment(session_id, request)
            return run(self.ctx, session_id, reduce, on_missing=lambda state: [])
        if missing:
            # The original read-only legacy path cannot backfill slots and does
            # NOT apply the summary-carrier or removed-copy folding policy.
            groups = {}
            for row in target:
                if row_rules._is_model_only_row(None, row):
                    continue
                key = row_rules._display_identity(row_rules._display_dedupe_key(None, row))
                current = groups.get(key)
                if current is None or _order(row['active']) > _order(current['active']) or (
                        _order(row['active']) == _order(current['active']) and row['id'] > current['id']):
                    groups[key] = row
            return list(groups.values())
        from .transcript_pages import later_tools, visible
        candidates = [row for row in target if visible(row)]
        later = later_tools(candidates)
        groups = {}
        for row in candidates:
            if row['id'] in later: continue
            key = row['display_order']
            current = groups.get(key)
            if current is None or (_order(row['active']), row['id']) > (_order(current['active']), current['id']):
                groups[key] = row
        return [groups[key] for key in sorted(groups, key=_order)]

    def transcript(self, session_id, request):
        if request.after_id is not None and (request.latest or request.offset):
            raise ValueError('after_id is incompatible with latest/offset paging')
        if request.after_id is not None and (request.view is TranscriptView.DISPLAY or request.include_lineage):
            raise ValueError('after_id is incompatible with display/lineage paging')
        ids = lineage(self.sessions, session_id) if request.include_lineage else (session_id,)
        if request.view is TranscriptView.DISPLAY and len(ids) <= 1:
            rows = self.display_segment(session_id, request)
        else:
            rows = self.selected(session_id, request.view, request.include_lineage)
        if request.view is not TranscriptView.DISPLAY and request.include_lineage and len(lineage(self.sessions, session_id)) > 1:
            # get_messages dedupes ALL/ACTIVE too when merging multiple segments;
            # get_messages_as_conversation deliberately does not.
            rows = row_rules._dedupe_display_generations(None, rows)
        if request.after_id is not None:
            rows = [row for row in rows if row['id'] > request.after_id]
        # Single SQL-backed segment uses SQLite LIMIT (negative = unlimited).
        # Legacy readonly and multi-segment paths historically slice in Python.
        sql_paging = len(ids) <= 1 and (request.view is not TranscriptView.DISPLAY or
            not any(row['session_id'] == session_id and (row['active'] == 1 or row['compacted'] == 1)
                    and (row['display_order'] is None or row['display_identity'] is None) for row in self.rows)
            or not self.ctx.read_only)
        limit = None if sql_paging and request.limit is not None and request.limit < 0 else request.limit
        offset = max(0, request.offset) if sql_paging else request.offset
        rows = (rows[::-1][offset:][:limit][::-1] if request.latest else rows[offset:][:limit])
        return tuple(record_rules._transcript_row(row_rules._row_to_message_dict(None, row,
            warn_context='physical transcript', summary_flag=True)) for row in rows)

    def around(self, session_id, anchor, window=5, *, bookend=None, keep_roles=('user','assistant')):
        rows = [row for row in self.rows if row['session_id'] == session_id]
        index = next((i for i,row in enumerate(rows) if row['id'] == anchor), None)
        if index is None:
            return (AnchoredWindow(window=(),before=0,after=0) if bookend is None else
                    AnchoredView(window=(),before=0,after=0,bookend_start=(),bookend_end=()))
        lo, hi = max(0,index-max(0,window)), min(len(rows),index+max(0,window)+1)
        def record(row):
            return record_rules._message_record(row_rules._row_to_message_dict(None, row,
                warn_context='physical anchored view',summary_flag=False))
        before, after = index-lo, hi-index-1
        if bookend is None:
            return AnchoredWindow(window=tuple(map(record,rows[lo:hi])),before=before,after=after)
        def keep(row):
            return keep_roles is None or row['role'] in keep_roles
        def nonempty(row):
            raw = row['content']
            # SQLite length(TEXT) stops at the first literal NUL; BLOB does not.
            return raw is not None and len(raw.split('\x00',1)[0] if isinstance(raw,str) else raw) > 0
        count = max(0,bookend)
        start = [record(row) for row in rows[:lo] if keep(row) and nonempty(row)][:count]
        end = [record(row) for row in rows[hi:] if keep(row) and nonempty(row)][-count:] if count else []
        return AnchoredView(window=tuple(record(row) for row in rows[lo:hi] if row['id']==anchor or keep(row)),
            before=before,after=after,bookend_start=tuple(start),bookend_end=tuple(end))
