"""Pure generation choice, joined to its original session by four-clock CAS.

No label-scoped reader, fabricated LocalStore, new epoch or SQLite evaluator.
The final typed read holds every original clock lock while reading the selected
session. A changed selection cut is recomputed only after proven HTTP 409 CAS.
"""
from __future__ import annotations

from ...authority.runtime import GenerationPick, GenerationRow, PinnedIdentity
from ...core.errors import AuthorityRefusal
from ...sqlite.conversation._store.retirement import RETIRED_PREFIX
from ...sqlite.conversation._store.terminal import identity_key
from .._worker_graph_rows import DOMAINS, bad, clocks
from .binding_rows import raw_has
from .transaction import CoordinationClient, GraphSnapshot, proven_conflict


def choose(state: GraphSnapshot, derive, pinned: PinnedIdentity | None, start: int):
    generation = start
    while True:
        sid = derive(generation)
        if not raw_has(state, RETIRED_PREFIX+sid):
            return generation, sid, False
        if pinned is not None and raw_has(state, identity_key(pinned.principal_id, sid, pinned.request_id)):
            return generation, sid, True
        generation += 1


def first(client: CoordinationClient, derive, pinned: PinnedIdentity | None, start: int) -> GenerationPick:
    for attempt in range(4):
        response = client.call('worker-graph/read')
        if response.keys() != {'revisions', *DOMAINS}:
            raise bad()
        revisions = clocks(response['revisions'])
        state = GraphSnapshot.decode({name: response[name] for name in DOMAINS})
        generation, sid, terminal_retry = choose(state, derive, pinned, start)
        if terminal_retry:
            # Original terminal identity intentionally wins before any row lookup.
            return GenerationPick(generation, sid, None)
        try:
            out = client.call('runtime/sessions/generation-row', session_id=sid, expected_revisions=revisions)
        except AuthorityRefusal as exc:
            if attempt == 3 or not proven_conflict(exc):
                raise
            continue
        if out.keys() != {'session'}:
            raise bad()
        row = out['session']
        if row is None:
            return GenerationPick(generation, sid, None)
        if (not isinstance(row, dict) or row.keys() != {'title', 'source', 'archived'}
                or not isinstance(row['title'], (str, type(None)))
                or not isinstance(row['source'], (str, type(None))) or type(row['archived']) is not bool):
            raise bad()
        return GenerationPick(generation, sid, GenerationRow(**row))
    raise AssertionError('unreachable bounded generation selection')
