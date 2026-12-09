"""Pure deferred acceptance over an owner-bound original session/graph cut."""
from __future__ import annotations

import copy
import json
from dataclasses import dataclass
from typing import Any

from ...authority.runtime import ChatPickParams, DeferredPick, SessionRuntimeState, parse_mutation
from ...core.canonical import canonical_json
from ...core.errors import AuthorityRefusal, PermanentStoreError
from persistence.authority.payloads import _sqlite_text
from persistence.authority.metadata_keys import DEFERRED_PICK_PREFIX
from .._worker_graph_rows import DOMAINS, bad
from .binding_rows import raw_get, raw_has, raw_put
from .runtime_state import _epoch, _payload
from .transaction import CoordinationClient, GraphSnapshot, GraphTransaction


def observation(value: Any) -> dict[str, Any]:
    if (not isinstance(value, dict) or value.keys() != {'session_id', 'state', 'revision', 'generation'}
            or not isinstance(value['session_id'], str) or value['state'] not in ('owned', 'missing', 'foreign')):
        raise bad()
    versions = (value['revision'], value['generation'])
    if value['state'] == 'owned':
        if any(type(n) is not int or not 0 <= n < 2**63 for n in versions):
            raise bad()
    elif versions != (None, None):
        raise bad()
    return copy.deepcopy(value)


@dataclass
class PickGraph(GraphSnapshot):
    observation: dict[str, Any]

    @classmethod
    def decode(cls, value: Any) -> PickGraph:
        graph = GraphSnapshot.decode({name: value[name] for name in DOMAINS})
        return cls(**graph.wire(), observation=observation(value['observation']))

    def wire(self) -> dict[str, Any]:
        return {**super().wire(), 'observation': observation(self.observation)}


class PickClient(CoordinationClient):
    def __init__(self, transport, owner, session_id: str):
        super().__init__(transport, owner)
        self.session_id = session_id

    def call(self, path: str, **body: Any) -> dict[str, Any]:
        result = super().call(path, session_id=self.session_id, **body)
        if path.endswith('/read'):
            observed = result.get('observation')
            if not isinstance(observed, dict) or observed.get('session_id') != self.session_id:
                raise bad()
        return result


class PickTransaction(GraphTransaction[PickGraph]):
    path = 'worker-graph/pick-observation'
    domains = (*DOMAINS, 'observation')
    snapshot_type = PickGraph


def defer(state: PickGraph, epoch: int, key: str, digest: str, session_id: str, pick: DeferredPick) -> dict[str, Any]:
    _epoch(state, epoch)
    if raw_has(state, key):
        receipt = json.loads(raw_get(state, key))
        if receipt['digest'] != digest:
            raise AuthorityRefusal('admission_conflict')
        if receipt['result'] is not None:
            return receipt['result']
    target = state.observation
    if target['state'] != 'owned':
        raise AuthorityRefusal('not_found' if target['state'] == 'missing' else 'owner_mismatch')
    payload = dict(pick.payload)
    accepted = {'principal_id': pick.principal_id, 'request_id': pick.request_id, 'payload': payload,
                'application_id': 'deferred-pick:'+pick.request_id}
    slot = DEFERRED_PICK_PREFIX+session_id
    current = json.loads(raw_get(state, slot)) if raw_has(state, slot) else {}
    if pick.operation == 'reasoning':
        current.get('payload', {}).pop('reasoning', None)
        value, picked = {**current, 'reasoning': accepted}, {'effort': payload['effort']}
    else:
        older = 'reasoning' in current and 'reasoning' not in payload
        value = {**accepted, **({'reasoning': current['reasoning']} if older else {})}
        picked = {'model': pick.shown or payload['model']}
    result = {'session_id': session_id, 'operation': pick.operation, 'status': 'deferred', **picked,
              'revision': target['revision'], 'execution_generation': target['generation']}
    raw_put(state, slot, _payload(value))
    if raw_has(state, key):
        raise PermanentStoreError('Deferred mutation receipt already exists')
    raw_put(state, key, _sqlite_text(canonical_json({'digest': digest, 'result': result})))
    return result


def prepare(state: PickGraph, epoch: int, key: str, digest: str, params: ChatPickParams) -> dict[str, Any] | SessionRuntimeState:
    _epoch(state, epoch)
    if raw_has(state, key):
        receipt = json.loads(raw_get(state, key))
        if receipt['digest'] != digest:
            raise AuthorityRefusal('admission_conflict')
        if receipt['result'] is not None:
            return receipt['result']
    target = state.observation
    if target['state'] != 'owned':
        raise AuthorityRefusal('not_found' if target['state'] == 'missing' else 'owner_mismatch')
    if target['revision'] != params.expected_revision:
        raise AuthorityRefusal('revision_conflict')
    if target['generation'] != params.expected_generation:
        raise AuthorityRefusal('stale_generation')
    return SessionRuntimeState(revision=target['revision'], generation=target['generation'])


class DeferredAcceptance:
    def prepare_chat_pick(
        self, epoch: int, *, key: str, digest: str, session_id: str, params: ChatPickParams
    ) -> dict[str, Any] | SessionRuntimeState:
        ctx = self._ctx
        if ctx.coordination_owner is None:
            return super().prepare_chat_pick(epoch, key=key, digest=digest, session_id=session_id, params=params)
        transaction = PickTransaction(PickClient(ctx.transport, ctx.coordination_owner, session_id), read_only=ctx.read_only)
        return transaction.run(lambda state: prepare(state, epoch, key, digest, params), write=False)

    def defer_model_pick(self, epoch: int, *, key: str, digest: str, session_id: str, pick: DeferredPick) -> dict[str, Any]:
        ctx = self._ctx
        if ctx.coordination_owner is None:
            return super().defer_model_pick(epoch, key=key, digest=digest, session_id=session_id, pick=pick)
        ctx.require_writable()
        parse_mutation(pick.operation, dict(pick.payload))
        transaction = PickTransaction(PickClient(ctx.transport, ctx.coordination_owner, session_id), read_only=ctx.read_only)
        return transaction.run(lambda state: defer(state, epoch, key, digest, session_id, pick), write=True)
