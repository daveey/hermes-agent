"""Rich SessionRecord from one owner-fenced original sessions + prompts cut.

No projected metadata, second GET, SQL evaluator, local fallback or retry. The
physical system_prompts table is shared by system_prompt_hash AND tool_names.
"""
from __future__ import annotations

from ...core.errors import PermanentStoreError
from persistence.conversation.session_records import session_record
from .._worker_graph_rows import bad
from .original_cells import scalar
from .record_pages import read_cut
from .session_records import _rows
from .transaction import CoordinationClient


def _key(value):
    # Both source JOIN operands have TEXT affinity. Neither coerces the other;
    # numeric storage classes compare numerically; BLOB/TEXT stay distinct.
    if value is None:
        return None
    return ('number' if type(value) in (int, float) else type(value).__name__, value)


def _prompts(value, *, bounded=True):
    if type(value) is not list or (bounded and len(value) > 10000):
        raise bad()
    prompts, orders = {}, set()
    for row in value:
        if type(row) is not dict or row.keys() != {'source_row_order', 'hash', 'prompt'}:
            raise bad()
        order = row['source_row_order']
        if type(order) is not int or not -(2**63) <= order < 2**63 or order in orders:
            raise bad()
        orders.add(order)
        key, body = _key(scalar(row['hash'])), scalar(row['prompt'])
        # SQLite's nullable TEXT PRIMARY KEY permits several NULL hashes; those
        # rows never match an equality JOIN. Non-NULL duplicates are corruption.
        if key is not None:
            if key in prompts:
                raise bad()
            prompts[key] = body
    return prompts


class HydratedSessionRecords:
    def __init__(self, ctx, session_id=None, *, title_catalog=False):
        if ctx.coordination_owner is None:
            raise PermanentStoreError('Physical rich session records require the existing owner')
        if title_catalog and session_id is not None:
            raise ValueError('Title catalogue cannot hydrate a target')
        route = 'runtime/sessions/original-cells/records/hydrated/'
        args = {} if session_id is None else dict(session_id=session_id)
        client = CoordinationClient(ctx.transport, ctx.coordination_owner)
        if title_catalog:
            value, paged = client.call(route + 'title-catalog/read', **args), False
        else:
            value, paged = read_cut(client, route + ('catalog/read' if session_id is None else 'read'),
                                    hydrated=True, **args)
        keys = {'sessions', 'messages', 'receipts', 'routing', 'prompts', 'prompt_revision'}
        if title_catalog:
            keys = keys | {'excluded_typed_legacy'}
        if type(value) is not dict or value.keys() != keys:
            raise bad()
        excluded = value.get('excluded_typed_legacy', [])
        if (type(excluded) is not list or any(type(sid) is not str or not sid for sid in excluded)
                or len(excluded) > 10000 or len(excluded) != len(set(excluded))):
            raise bad()
        revision = value['prompt_revision']
        if type(revision) is not int or not 0 <= revision < 2**63:
            raise bad()
        self.rows = _rows({key: value[key] for key in ('sessions', 'messages', 'receipts', 'routing')}, bounded=not paged)
        if self.rows.keys() & set(excluded):
            raise bad()
        self.excluded_typed_legacy = frozenset(excluded)
        self.prompts = _prompts(value['prompts'], bounded=not paged)
        self.messages = value['messages']
        self.receipts = value['receipts']

    def get(self, session_id, *, resolve_tools=True):
        original = self.rows.get(session_id)
        if original is None:
            return None
        row = dict(original)
        references = [('system_prompt', 'system_prompt_hash')]
        if resolve_tools:
            references.append(('tool_names', 'tool_names'))
        for column, reference in references:
            body = self.prompts.get(_key(row[reference]))
            if body is not None:  # COALESCE, not truthiness: empty TEXT is a body.
                row[column] = body
        return session_record(row)
