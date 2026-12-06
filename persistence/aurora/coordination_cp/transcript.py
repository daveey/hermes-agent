"""Typed physical transcript commands; no SQL ingress or uncertain replay."""
from __future__ import annotations

import hashlib
import json
import re

from ...core.errors import AuthorityRefusal, PermanentStoreError
from .._runtime_physical import observation
from .._worker_graph_rows import bad, clocks
from .original_cells import scalar
from .session_records import _rows
from .transaction import CoordinationClient, proven_conflict

COLUMNS = (
    'id', 'session_id', 'role', 'content', 'tool_call_id', 'tool_calls',
    'tool_name', 'effect_disposition', 'timestamp', 'token_count',
    'finish_reason', 'reasoning', 'reasoning_content', 'reasoning_details',
    'codex_reasoning_items', 'codex_message_items', 'platform_message_id',
    'observed', '_compressed_summary', 'active', 'compacted', 'api_content',
    'display_kind', 'display_metadata', 'display_identity', 'display_order',
    'message_uid', 'absorbed_message_uids', 'tool_call_uids', 'tool_call_uid',
)
PATH = 'runtime/transcript/'


def prepare(value):
    if (type(value) is not dict or value.keys() != {'revisions','source','cut'}
            or type(value['cut']) is not str or re.fullmatch('[0-9a-f]{64}',value['cut']) is None):
        raise bad()
    revisions = clocks(value['revisions'])
    source = value['source']
    if (type(source) is not dict or source.keys() != {'original','messages','sequence'}
            or type(source['messages']) is not list or len(source['messages']) > 100000
            or type(source['sequence']) is not int or not 0 <= source['sequence'] < 2**63):
        raise bad()
    rows = _rows(source['original'])
    seen = set()
    previous = None
    for wire in source['messages']:
        if type(wire) is not dict or wire.keys() != set(COLUMNS):
            raise bad()
        row = {key:scalar(cell) for key,cell in wire.items()}
        mid = row['id']
        if (type(mid) is not int or mid in seen or mid > source['sequence']
                or row['session_id'] not in rows or (previous is not None and mid <= previous)):
            raise bad()
        previous = mid
        seen.add(mid)
    try:
        raw = json.dumps(source,ensure_ascii=False,sort_keys=True,separators=(',',':'),allow_nan=False).encode('utf-8')
    except (ValueError,TypeError,UnicodeError,RecursionError) as exc:
        raise bad() from exc
    if hashlib.sha256(raw).hexdigest() != value['cut']:
        raise bad()
    return revisions, rows


def clear(ctx, session_id):
    ctx.require_writable()
    if ctx.coordination_owner is None:
        raise PermanentStoreError('Physical transcript requires the existing owner')
    client = CoordinationClient(ctx.transport,ctx.coordination_owner)
    for attempt in range(4):
        epoch = observation(ctx)['epoch']
        if epoch is None:
            raise AuthorityRefusal('stale_epoch')
        cut = client.call(PATH+'read',session_id=session_id,epoch=epoch)
        revisions, rows = prepare(cut)
        ctx.require_writable()
        try:
            ack = client.call(PATH+'clear',session_id=session_id,epoch=epoch,
                              expected_revisions=revisions,expected_cut=cut['cut'])
        except AuthorityRefusal as exc:
            if attempt == 3 or not proven_conflict(exc):
                raise
            continue
        expected = session_id in rows
        expected_clocks = revisions | dict(authority=revisions['authority']+int(expected))
        if (type(ack) is not dict or ack.keys() != {'cleared','revisions'}
                or type(ack['cleared']) is not bool or ack['cleared'] is not expected
                or clocks(ack['revisions']) != expected_clocks):
            raise bad()
        return
    raise AssertionError('unreachable bounded transcript clear')
