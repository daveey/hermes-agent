"""Atomic chat pick receipt plus ORIGINAL session revision, never session metadata."""
from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from ...authority.runtime import ChatPickParams, SessionRuntimeState
from ...core.canonical import canonical_json
from ...core.errors import AuthorityRefusal, PermanentStoreError
from persistence.authority.payloads import _sqlite_text
from .._worker_graph_rows import DOMAINS, bad, clocks
from .binding_rows import raw_has, raw_put
from .deferred_acceptance import PickClient, PickGraph, prepare
from .transaction import detached, proven_conflict


def commit(client: PickClient, epoch: int, key: str, digest: str, params: ChatPickParams,
           result: Mapping[str, Any]) -> dict[str, Any]:
    for attempt in range(4):
        response = client.call('worker-graph/pick-observation/read')
        if response.keys() != {'revisions', *DOMAINS, 'observation'}:
            raise bad()
        revisions = clocks(response['revisions'])
        state = PickGraph.decode(response)
        prepared = prepare(state, epoch, key, digest, params)
        if not isinstance(prepared, SessionRuntimeState):
            # Exact retry is a read-only return, even after deletion/owner change.
            return prepared
        if raw_has(state, key):
            raise PermanentStoreError('Chat mutation receipt already exists')
        if prepared.revision == 2**63-1 or max(revisions.values()) == 2**63-1:
            raise bad()
        committed = {**result, 'revision': prepared.revision+1}
        detached(committed)
        raw_put(state, key, _sqlite_text(canonical_json({'digest': digest, 'result': committed})))
        try:
            ack = client.call('worker-graph/pick-observation/commit', expected_revisions=revisions, **state.wire())
        except AuthorityRefusal as exc:
            if attempt == 3 or not proven_conflict(exc):
                raise
            continue
        if (ack.keys() != {'revisions', 'session_revision'} or type(ack['session_revision']) is not int
                or ack['session_revision'] != prepared.revision+1
                or clocks(ack['revisions']) != {d: v+1 for d, v in revisions.items()}):
            raise bad()
        return committed
    raise AssertionError('unreachable bounded chat commit')


class ChatPickCommit:
    def commit_chat_pick(
        self, epoch: int, *, key: str, digest: str, session_id: str, params: ChatPickParams, result: Mapping[str, Any]
    ) -> dict[str, Any]:
        ctx = self._ctx
        if ctx.coordination_owner is None:
            return super().commit_chat_pick(epoch, key=key, digest=digest, session_id=session_id, params=params, result=result)
        ctx.require_writable()
        return commit(PickClient(ctx.transport, ctx.coordination_owner, session_id), epoch, key, digest, params, result)
