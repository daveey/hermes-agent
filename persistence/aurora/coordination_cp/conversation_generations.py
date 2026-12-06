"""The original durable (source, session_key) boundary, never a session aggregate.

This is distinct from runtime_generation. The CP stores the original table
under the existing authority revision; deletion of sessions cannot reset it.
"""
from __future__ import annotations

from ...conversation.messages import ConversationPeer
from .._base import Context, refuse
from .._worker_graph_rows import bad
from .transaction import CoordinationClient


def latest(ctx: Context, peer: ConversationPeer) -> int | None:
    if not peer.session_key or not peer.source:
        return None
    if ctx.coordination_owner is None:
        refuse('messages.latest_conversation_boundary')
    response = CoordinationClient(ctx.transport, ctx.coordination_owner).call('authority/generations/read')
    if (response.keys() != {'revision', 'generations'} or type(response['revision']) is not int
            or not 0 <= response['revision'] < 2**63):
        raise bad()
    rows = response['generations']
    if not isinstance(rows, list) or len(rows) > 10000:
        raise bad()
    seen = set()
    generation = 0
    for row in rows:
        if (not isinstance(row, dict) or row.keys() != {'source', 'session_key', 'generation'}
                or not isinstance(row['source'], str) or not isinstance(row['session_key'], str)
                or type(row['generation']) is not int or not -(2**63) <= row['generation'] < 2**63):
            raise bad()
        key = row['source'], row['session_key']
        try:
            for value in key:
                value.encode('utf-8', errors='strict')
        except UnicodeEncodeError as exc:
            raise bad() from exc
        if key in seen:
            raise bad()
        seen.add(key)
        if key == (peer.source, peer.session_key):
            generation = row['generation']
    return generation if generation > 0 else None
