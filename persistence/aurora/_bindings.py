"""Session bindings on typed current-state and per-session receipt APIs."""
from __future__ import annotations

import json

from ..authority.bindings import ApiBinding
from ..core.errors import AuthorityRefusal, PermanentStoreError
from ..core.identity import SessionId
from ._state import StateRows
from ..authority.admissions import raise_gate
from ._runtime import AuroraRuntime
from ._sessions import AuroraSessions
from .coordination_cp.materialization import put_session
from ._routing import AuroraRouting
from .coordination_cp.history_authorization import authorize
from .coordination_cp.relational_bindings import RelationalBindings


class AuroraBindings(RelationalBindings):
    def __init__(self, transaction, ctx, *, session_ctx):
        super().__init__(transaction, ctx, session_ctx=session_ctx)
        self._bindings = StateRows(session_ctx, 'bindings')

    def _binding(self, sid):
        row = self._bindings.get(sid)
        return None if row is None else row['metadata'].get('api_binding')

    def api_binding(self, session_id):
        value = self._binding(session_id)
        if value is None:
            return None
        identity = value.get('room_identity')
        return ApiBinding(profile_id=value['profile_id'], session_id=SessionId(value['session_id']), route=value['route'],
            entry=value['entry'], declared_key=value.get('declared_key'), storage_source=value.get('storage_source', 'api_server'),
            room_identity=tuple(identity) if identity is not None else None, room_generation=int(value.get('room_generation', 0)))

    def declared_session(self, declared_key):
        for row in self._bindings.list():
            value = row['metadata'].get('api_binding')
            if value and value.get('declared_key') == declared_key:
                return SessionId(value['session_id'])
        return None

    def bind_api(self, *, epoch, binding, gate=None, walked_from=None):
        if AuroraRuntime(self._effective_session_ctx()).current_epoch() != epoch:
            raise AuthorityRefusal('stale_epoch')
        raise_gate(gate)
        saved = self.api_binding(binding.session_id)
        if saved is not None:
            if saved.storage_source != binding.storage_source:
                raise AuthorityRefusal('permission_denied')
            if binding.declared_key and saved.declared_key != binding.declared_key:
                raise AuthorityRefusal('admission_conflict')
            self._publish_api_route(binding)
            return
        if binding.declared_key:
            held = self.declared_session(binding.declared_key)
            if held is not None and held != binding.session_id:
                raise AuthorityRefusal('admission_conflict')
        ctx = self._effective_session_ctx()
        record = AuroraSessions(ctx).get(binding.session_id)
        if record is not None and record.source != binding.storage_source:
            raise AuthorityRefusal('permission_denied')
        if record is None:
            response = put_session(ctx, binding.session_id, {
                **ctx.runtime_fields(), 'source': binding.storage_source, 'profile_name': ctx.profile,
                'title': binding.title, 'hidden': binding.storage_source == 'bot_room', 'started_at': binding.started_at,
                'metadata': {'user_id': binding.origin.get('user_id'), 'session_key': binding.route,
                             'chat_id': binding.origin.get('chat_id'), 'chat_type': binding.origin.get('chat_type'),
                             'origin': dict(binding.origin)},
            }, ensure=True)
            if not isinstance(response, dict) or response.get('session', {}).get('id') != binding.session_id:
                raise PermanentStoreError('Invalid API session creation acknowledgement')
        self._bindings.put(binding.session_id, worker_id=binding.storage_source, session_id=binding.session_id,
                           metadata={'api_binding': dict(binding.receipt)}, ttl_seconds=2592000)
        self._publish_api_route(binding)

    def _publish_api_route(self, binding):
        AuroraRouting(self._effective_session_ctx(), None).upsert_routing_entry(binding.route, json.dumps(dict(binding.entry)))

    def history_binding(self, session_id):
        row = self._bindings.get(session_id)
        return None if row is None else row['metadata'].get('history_binding')

    def target_has_history(self, session_id):
        return AuroraSessions(self._effective_session_ctx()).get(session_id) is not None

    def retained_origin(self, session_id, *, epoch, source=None):
        return None

    def retained_origin_view(self, session_id, *, epoch, source=None):
        raise AuthorityRefusal('storage_unavailable')

    def authorize_history(self, *, session_id, profile_id, subject, may_create, native_transport=None, owner=None):
        r = AuroraSessions(self._effective_session_ctx()).get(session_id)
        row = None if r is None else dict(id=session_id, source=r.source, user_id=r.user_id,
            session_key=r.session_key, chat_id=r.chat_id, origin_json=json.dumps(r.origin) if r.origin else None,
            profile_name=r.profile_name)
        value = self.history_binding(session_id)
        return authorize(row, {'present': value is not None, 'value': value}, own_profile=self._ctx.scope.name,
                         subject=subject, may_create=may_create, native_transport=native_transport, owner=owner)
