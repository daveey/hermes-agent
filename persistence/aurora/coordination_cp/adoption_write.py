"""Pure compression-adoption transition joined to exact original rows on CP.

All source predicates are recomputed only on proven CAS conflict. Unknown HTTP
outcomes propagate: a committed receipt must never be replayed speculatively.
"""
from __future__ import annotations

import json
import re

from ...core.canonical import canonical_json
from ...core.errors import AuthorityRefusal
from persistence.authority.receipt_codec import binding_record, with_adopted_compression
from persistence.authority.metadata_keys import POLICY_PREFIX
from .._worker_graph_rows import bad, clocks
from .original_adoption import AdoptionObservation, _COLUMNS
from .session_records import _rows
from .transaction import proven_conflict

PATH = 'runtime/sessions/original-cells/adoption/transition'


def prepare(value, session_id, expected, *, receipts=None):
    if (type(value) is not dict or value.keys() != {'revisions', 'original', 'cut'}
            or type(value['cut']) is not str or re.fullmatch('[0-9a-f]{64}', value['cut']) is None):
        raise bad()
    revisions = clocks(value['revisions'])
    original = value['original']
    rows = _rows(original)
    # Validate full source-row shape before reducing the exact legacy subset.
    cut = AdoptionObservation(original | dict(sessions=[
        {key: row[key] for key in _COLUMNS | {'chat_id', 'user_id'}} for row in original['sessions']]))
    raw = cut.original.receipts.get(POLICY_PREFIX + session_id)
    try:
        saved = json.loads(raw)
        logical = saved if receipts is None else json.loads(receipts.policy(raw, write=False))
        if binding_record(logical) != expected:
            return None
    except AuthorityRefusal:
        return None  # the original expected-binding comparison refuses no mutation
    except (TypeError, ValueError, KeyError, AttributeError, RecursionError) as exc:
        raise bad() from exc
    candidate = cut.adoptable(binding_record(saved))
    if candidate is None:
        return None
    children, routed = candidate
    updated = with_adopted_compression(saved, children)
    cut.original.validate(binding_record(updated))
    source = rows.get(session_id)
    if source is None or type(source['runtime_revision']) is not int or not 0 <= source['runtime_revision'] < 2**63-1:
        raise bad()
    return dict(expected_revisions=revisions, expected_cut=value['cut'],
                receipt_json=canonical_json(updated), routing_json=canonical_json(dict(routed, session_id=children[-1]))), source['runtime_revision']


def adopt(transaction, *, epoch, session_id, expected):
    with transaction._lock:
        transaction.ensure_open(write=True)
        for attempt in range(4):
            observed = transaction.client.call(PATH + '/read', session_id=session_id, epoch=epoch)
            proposal = prepare(observed, session_id, expected, receipts=getattr(transaction.client, 'receipts', None))
            transaction.ensure_open(write=True)
            if proposal is None:
                return
            body, revision = proposal
            try:
                ack = transaction.client.call(PATH + '/replace', session_id=session_id, epoch=epoch, **body)
            except AuthorityRefusal as exc:
                if attempt == 3 or not proven_conflict(exc):
                    raise
                continue
            expected_clocks = body['expected_revisions'] | dict(authority=body['expected_revisions']['authority']+1)
            if (type(ack) is not dict or ack.keys() != {'revisions', 'runtime_revision'}
                    or clocks(ack['revisions']) != expected_clocks or type(ack['runtime_revision']) is not int
                    or ack['runtime_revision'] != revision+1):
                raise bad()
            return
        raise AssertionError('unreachable bounded adoption transition')
