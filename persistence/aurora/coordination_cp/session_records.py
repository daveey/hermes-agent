"""Original whole-row consumers; never reconstruct source cells from projections.

The versioned cut is owner/readiness fenced by CP and carries physical source
row order. No SQL evaluator, follow-up GET, clock, import or write occurs here.
Prompt-resolving consumers must use a joined prompt cut, not assume hash bodies.
"""
from __future__ import annotations

from ...conversation.sessions import SessionListRow
from ...core.errors import PermanentStoreError
from ...core.identity import SessionId
from ...sqlite.conversation._store.messages import _is_explicit_fork_child_row
from .._worker_graph_rows import bad
from .original_cells import scalar
from .original_compression import _order
from .record_pages import read_cut
from .transaction import CoordinationClient

# Versioned physical columns of session-record-v1, not SessionRecord's derived
# projection. Retain nullable, malformed JSON and non-TEXT storage classes.
RECORD_COLUMNS = (
    'id', 'runtime_revision', 'runtime_generation', 'source', 'created_source', 'user_id', 'session_key', 'chat_id',
    'chat_type', 'thread_id', 'display_name', 'origin_json', 'expiry_finalized', 'model', 'model_config',
    'system_prompt', 'system_prompt_hash', 'parent_session_id', 'started_at', 'ended_at', 'end_reason',
    'message_count', 'tool_call_count', 'input_tokens', 'output_tokens', 'cache_read_tokens', 'cache_write_tokens',
    'reasoning_tokens', 'cwd', 'git_branch', 'git_repo_root', 'git_metadata_generation', 'billing_provider',
    'billing_base_url', 'billing_mode', 'estimated_cost_usd', 'actual_cost_usd', 'cost_status', 'cost_source',
    'pricing_version', 'title', 'title_source', 'last_activity_at', 'last_activity_description',
    'last_activity_provenance', 'api_call_count', 'handoff_state', 'handoff_platform', 'handoff_error',
    'compression_failure_cooldown_until', 'compression_failure_error', 'compression_fallback_streak',
    'compression_ineffective_count', 'compression_recovery_deadline', 'compression_overload_streak', 'profile_name',
    'transport_profile', 'rewind_count', 'archived', 'auto_archived', 'pinned', 'hidden', 'last_read_at',
    'tool_names', 'transcript_revision', 'prompt_cache_clock',
)
_KEYS = frozenset(RECORD_COLUMNS) | {'source_row_order'}


def _rows(value, *, bounded=True):
    if (type(value) is not dict or value.keys() != {'sessions', 'messages', 'receipts', 'routing'}
            or any(type(value[key]) is not list for key in value)
            or (bounded and (len(value['sessions']) > 10000 or len(value['messages']) > 100000
                             or len(value['receipts']) > 10000 or len(value['routing']) > 10000))):
        raise bad()
    rows, ids, orders = [], set(), set()
    for raw in value['sessions']:
        if type(raw) is not dict or raw.keys() != _KEYS:
            raise bad()
        row = {key: scalar(cell) for key, cell in raw.items()}
        sid, order = row['id'], row['source_row_order']
        if (type(sid) is not str or type(order) is not int or sid in ids or order in orders):
            raise bad()
        ids.add(sid)
        orders.add(order)
        rows.append(row)
    # Recheck order on the detached boundary rather than trusting wire order.
    return {row['id']: row for row in sorted(rows, key=lambda row: row['source_row_order'])}


class SessionRecords:
    def __init__(self, ctx, session_id):
        if ctx.coordination_owner is None:
            raise PermanentStoreError('Physical session records require the existing owner')
        client = CoordinationClient(ctx.transport, ctx.coordination_owner)
        value, paged = read_cut(client, 'runtime/sessions/original-cells/records/read', session_id=session_id)
        self.rows = _rows(value, bounded=not paged)

    def list_row(self, session_id):
        row = self.rows.get(session_id)
        if row is None:
            return None
        # This public picker operation deliberately skips prompt JOINs, config
        # parsing and trusted-epoch degradation in the rich SessionRecord path.
        return SessionListRow(session_id=SessionId(row['id']), source=row['source'] or '', title=row['title'],
            started_at=float(row['started_at'] or 0.), ended_at=row['ended_at'], message_count=row['message_count'],
            model=row['model'], hidden=bool(row['hidden']), archived=bool(row['archived']))

    def _compression_child(self, child):
        parent_id = child['parent_session_id']
        if not parent_id or _is_explicit_fork_child_row(None, child, include_reset=True):
            return False
        parent = self.rows.get(parent_id)
        return parent is not None and parent['end_reason'] == 'compression'

    def lineage(self, session_id):
        session = self.rows.get(session_id)
        if session is None:
            return ()
        if _is_explicit_fork_child_row(None, session):
            return (SessionId(session_id),)
        root, ancestors = session, {session_id}
        while self._compression_child(root):
            parent = self.rows.get(root['parent_session_id'])
            if parent is None or parent['id'] in ancestors:
                break
            root = parent
            ancestors.add(root['id'])
        lineage, seen, current = [SessionId(root['id'])], {root['id']}, root
        while current['end_reason'] == 'compression':
            # Python stable sorting retains the physical rowid scan for equal
            # started_at values, unlike CP's id/projected-lineage tie-breaker.
            children = sorted((row for row in self.rows.values() if row['parent_session_id'] == current['id']),
                              key=lambda row: _order(row['started_at']))
            child = next((row for row in children if self._compression_child(row)), None)
            if child is None or child['id'] in seen:
                break
            lineage.append(SessionId(child['id']))
            seen.add(child['id'])
            current = child
        return tuple(lineage) if session_id in lineage else (SessionId(session_id),)
