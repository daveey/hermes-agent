"""Compose loopback startup and physical-record wires for the shell WS probe."""
from types import SimpleNamespace

from tests.nix.test_packaged_startup_cp import fixture_module
from tests.persistence.aurora.physical_wire import PhysicalWire


def fixture(*, install_id='a' * 32):
    module = fixture_module()
    base = module.StartupState

    class ShellState(base):
        def __init__(self):
            super().__init__()
            self.physical = PhysicalWire(SimpleNamespace(), install_id=install_id)
            self.runtime_wires = {}
            self.typed_messages = {}
            self.bindings = {}
            self.prompts = []
            self.prompt_revision = 0
            self.session_configs = {}

        def dispatch(self, method, path, body):
            if (method, path) == ('GET', '/v1/sessions'):
                return self.list_sessions(method, path, body)
            if path.startswith('/v1/state/session-configs/'):
                return self.session_config_route(method, path, body)
            if path.startswith('/v1/state/bindings'):
                return self.binding_route(method, path, body)
            if path.startswith('/v1/state/session-receipts'):
                return self.receipt_route(method, path, body)
            if path.startswith('/v1/sessions/') and '/turn-lease' in path:
                return self.turn_lease_route(method, path, body)
            if path.startswith(('/v1/sessions/', '/v1/admissions/')) and method != 'PUT':
                return self.runtime_route(method, path, body)
            if path in ('/v1/coordination/runtime/admissions/read', '/v1/runtime/admissions'):
                return self.runtime_route(method, path, body)
            if path.startswith('/v1/coordination/state-meta'):
                return self.metadata_route(method, path, body)
            if path.endswith('/authority/generations/read'):
                return 200, dict(revision=0, generations=[])
            if '/transcript/edit/session/' in path or '/sessions/prompts/' in path:
                return self.transcript_route(method, path, body)
            if path.endswith('/runtime/transcript/edit/read'):
                import copy
                from tests.persistence.aurora.cell_codec import digest

                owner = (body['install_id'], body['profile_home'])
                source = dict(transcript=self.physical.transcript(owner),
                              workers=copy.deepcopy(self.owners[owner]['graph']['workers']), native_lease=None)
                return 200, dict(source=source, revisions=self.physical.clocks.copy(), cut=digest(source))
            if path.endswith('/conditional/read') and '/runtime/latest/' not in path:
                return 404, {'detail': 'Not Found'}
            if method == 'PUT' and path.startswith('/v1/coordination/config-snapshots/'):
                from persistence.aurora.coordination_cp.snapshots import canonical, digest
                payload = body['payload']
                assert path.rsplit('/', 1)[1] == digest(payload)
                return 200, dict(config_hash=digest(payload), payload=payload, byte_size=len(canonical(payload)))
            if path == '/v1/coordination/runtime/bindings/receipt/read':
                owner = (body['install_id'], body['profile_home'])
                rows = self.owners[owner]['graph']['authority']['receipts']
                key = 'gateway.local_policy.v1:' + body['session_id']
                return 200, {'value': next((r['value'] for r in rows if r['key'] == key), None)}
            if path == '/v1/coordination/runtime/sessions/read':
                owner = (body['install_id'], body['profile_home'])
                row = self.physical.rows.get((owner, body['session_id']))
                return 200, {'session': None if row is None else {
                    'id': row['id'], 'profile_name': row['profile_name']}}
            if path.endswith('/sessions/lineage/read'):
                owner = (body['install_id'], body['profile_home'])
                row = self.physical.rows.get((owner, body['session_id']))
                return 200, dict(session=None if row is None else {'chat_id': row['chat_id']},
                                 receipts=self.owners[owner]['graph']['authority']['receipts'])
            if path.endswith(('/original-cells/adoption/read', '/sessions/original-cells/read')):
                owner = (body['install_id'], body['profile_home'])
                original = self.physical.original(owner)
                columns = {'id', 'parent_session_id', 'end_reason', 'model_config', 'source',
                           'created_source', 'session_key', 'ended_at', 'started_at', 'last_activity_at'}
                if path.endswith('/adoption/read'):
                    columns |= {'chat_id', 'user_id'}
                else:
                    original.pop('routing')
                original['sessions'] = [{k: v for k, v in row.items() if k in columns}
                                        for row in original['sessions']]
                return 200, original
            physical = ('/records/', '/transcript/', '/original-cells/catalog/', '/sessions/listing/')
            if method == 'PUT' or any(part in path for part in physical):
                return self.physical_route(method, path, body)
            return self.base_route(method, path, body)

        def base_route(self, method, path, body):
            result = super().dispatch(method, path, body)
            if path.endswith(('/worker-graph/patch', '/worker-graph/replace')) and result[0] == 200:
                self._materialize_targets(body)
            return result

        def list_sessions(self, method, path, body):
            import httpx
            from tests.hermes_cli._fake_aurora_cp import _FakeControlPlane

            wire = _FakeControlPlane()
            owner = (body.get('install_id'), body.get('profile_home'))
            wire.sessions = {sid: {**item, 'metadata': {
                key: item.get(key) for key in ('model_config', 'created_source')
            }} for (key, sid), item in self.physical.rows.items()
                if owner == (None, None) or key == owner}
            response = wire.handler(httpx.Request(method, 'http://fixture' + path, params=body))
            return response.status_code, response.json()

        def session_config_route(self, method, path, body):
            import hashlib
            from persistence.aurora._session_configs import canonical

            owner = (body['install_id'], body['profile_home'])
            key = path.rsplit('/', 1)[1]
            if method == 'PUT':
                assert hashlib.sha256(canonical(body['config']).encode()).hexdigest() == key
                self.session_configs[(owner, key)] = body['config']
            config = self.session_configs.get((owner, key))
            return (200, dict(config_hash=key, config=config)) if config is not None else (404, dict(detail='Not Found'))

        def physical_route(self, method, path, body):
            result = self.physical.dispatch(method, path, body)
            assert result is not None, (method, path, body)
            status, value = result
            if method == 'PUT':
                owner = body.get('physical_owner', body)
                row = self.physical.rows[((owner['install_id'], owner['profile_home']), value['session']['id'])]
                metadata = body.get('metadata', {})
                for field in ('runtime_revision', 'runtime_generation'):
                    if row[field] is None:
                        row[field] = 0
                for field in ('title', 'hidden'):
                    if field in body:
                        row[field] = int(body[field]) if field == 'hidden' else body[field]
                origin = metadata.get('origin') or {}
                for field in ('session_key', 'chat_id', 'user_id', 'model_config'):
                    # An API binding names its chat and user only through the origin it stores.
                    value_ = metadata.get(field) or (origin.get(field) if field in ('chat_id', 'user_id') else None)
                    # A later write that carries no such metadata keeps what the binding stored.
                    if value_ is not None or row.get(field) is None:
                        row[field] = value_
            if path.endswith('/hydrated/title-catalog/read'):
                value['excluded_typed_legacy'] = []
            return status, value

        def binding_route(self, method, path, body):
            from urllib.parse import unquote

            owner = (body['install_id'], body['profile_home'])
            rows = self.bindings.setdefault(owner, {})
            if path == '/v1/state/bindings':
                return 200, dict(items=list(rows.values()), next_cursor=None)
            sid = unquote(path.rsplit('/', 1)[1])
            if method == 'GET':
                return (200, rows[sid]) if sid in rows else (404, dict(detail='Not Found'))
            if method == 'PUT':
                rows[sid] = {k: body[k] for k in ('worker_id', 'session_id', 'metadata')}
                return 200, rows[sid]
            if method == 'DELETE':
                rows.pop(sid, None)
                return 200, dict(deleted=True)
            raise AssertionError((method, path))

        def receipt_route(self, method, path, body):
            from urllib.parse import unquote

            owner = (body['install_id'], body['profile_home'])
            rows = self.owners[owner]['graph']['authority']['receipts']
            prefix = 'gateway.local_policy.v1:'
            if path == '/v1/state/session-receipts' and method == 'GET':
                limit = int(body.get('limit', 50))
                items = sorted((dict(session_id=r['key'][len(prefix):], receipt=r['value'])
                                for r in rows if r['key'].startswith(prefix)), key=lambda r: r['session_id'])
                items = [r for r in items if r['session_id'] > body.get('after', '')]
                return 200, dict(items=items[:limit],
                                 next_cursor=items[limit-1]['session_id'] if len(items) > limit else None)
            if path.endswith('/adoption/read'):
                from datetime import UTC, datetime
                from tests.persistence.aurora.cell_codec import digest

                sid = unquote(path.split('/')[4])
                raw = next(r['value'] for r in rows if r['key'] == prefix + sid)
                item = self.physical.rows[(owner, sid)]
                record = {**item, 'metadata': {k: item.get(k) for k in
                    ('session_key', 'chat_id', 'user_id', 'end_reason', 'created_source', 'model_config')},
                    'coordination_install_id': owner[0], 'coordination_profile_home': owner[1]}
                for field in ('started_at', 'ended_at'):
                    if isinstance(record[field], (float, int)):
                        record[field] = datetime.fromtimestamp(record[field], UTC).isoformat()
                source = dict(receipt=raw, adopted_lineage=None, sessions=[record])
                return 200, dict(source=source, cut=digest(source))
            sid = unquote(path.rsplit('/', 1)[1])
            key = prefix + sid
            current = next((r for r in rows if r['key'] == key), None)
            if method == 'GET':
                return (200, dict(receipt=current['value'])) if current else (404, dict(detail='Not Found'))
            if method == 'PUT':
                old = current['value'] if current else None
                if old != body['expected_receipt']:
                    return 409, dict(detail=dict(reason='revision_conflict'))
                if current:
                    current['value'] = body['receipt']
                else:
                    rows.append(dict(key=key, value=body['receipt']))
                self.owners[owner]['clocks']['authority'] += 1
                return 200, dict(receipt=body['receipt'], created=current is None)
            return 404, dict(detail='Unsupported receipt fixture route')

        def transcript_route(self, method, path, body):
            if '/transcript/edit/session/' in path or '/sessions/prompts/' in path:
                from tests.persistence.aurora.cell_codec import cell, digest
                from tests.persistence.aurora.cell_codec import scalar

                owner = (body['install_id'], body['profile_home'])
                physical = self.physical
                current = physical.rows.get((owner, body['session_id']))
                if '/edit/session/' in path:
                    source = None if current is None else {k: (v if k == 'source_row_order' else cell(v))
                                                           for k, v in current.items()}
                    if path.endswith('/read'):
                        return 200, dict(session=source, revisions=physical.clocks.copy(), cut=digest(source))
                    if body['expected_revisions'] != physical.clocks or body['expected_cut'] != digest(source):
                        return 409, {'detail': {'reason': 'revision_conflict'}}
                    current.update({k: scalar(v) for k, v in body['changes'].items()})
                    physical.clocks['authority'] += 1
                    return 200, dict(revisions=physical.clocks.copy())
                source = physical.original(owner) | dict(prompts=self.prompts, prompt_revision=self.prompt_revision)
                if path.endswith('/read'):
                    return 200, dict(source=source, revisions=physical.clocks.copy(), cut=digest(source))
                if body['expected_revisions'] != physical.clocks or body['expected_cut'] != digest(source):
                    return 409, {'detail': {'reason': 'revision_conflict'}}
                self.prompt_revision += int(self.prompts != body['prompts'])
                self.prompts = body['prompts']
                for encoded in body['sessions']:
                    item = {k: scalar(v) for k, v in encoded.items()}
                    physical.rows[(owner, item['id'])] = item
                physical.clocks['authority'] += 1
                return 200, dict(revisions=physical.clocks.copy(), prompt_revision=self.prompt_revision)

        def turn_lease_route(self, method, path, body):
            import time
            from urllib.parse import unquote

            sid = unquote(path.split('/')[3])
            leases = self.__dict__.setdefault('turn_leases', {})
            now, cur = time.time(), leases.get(sid)
            if cur is not None and cur['expires_at'] <= now:
                cur = leases.pop(sid)
                cur = None
            ttl = max(0.1, float(body.get('ttl_seconds') or 300.0))
            if method == 'DELETE':
                released = cur is not None and cur['holder'] == body.get('holder')
                if released:
                    del leases[sid]
                return 200, dict(released=released)
            if method == 'GET':
                return 200, dict(lease=cur)
            if path.endswith('/refresh'):
                if cur is None or cur['holder'] != body.get('holder'):
                    return 200, dict(refreshed=False, lease=None)
                cur['expires_at'] = now + ttl
                return 200, dict(refreshed=True, lease=cur)
            if cur is not None and cur['holder'] != body['holder']:
                return 200, dict(acquired=False, lease=cur)
            lease = dict(session_id=sid, conversation_id=sid, holder=body['holder'],
                         acquired_at=cur['acquired_at'] if cur else now, expires_at=now + ttl)
            leases[sid] = lease
            return 200, dict(acquired=True, lease=lease)

        def runtime_route(self, method, path, body):
            if path.startswith(('/v1/sessions/', '/v1/admissions/')) and method != 'PUT':
                import httpx
                from tests.hermes_cli._fake_aurora_cp import _FakeControlPlane

                data = body.get('physical_owner', body)
                if 'install_id' not in data:
                    # Exact typed reads carry only the session ID. The CP owns
                    # the row-to-physical-home lookup, not the client query.
                    from urllib.parse import unquote
                    sid = unquote(path.split('/')[3])
                    if path.startswith('/v1/admissions/'):
                        owners = [key for key, held in self.runtime_wires.items() if sid in held.admissions]
                    else:
                        owners = [key for key, row_id in self.physical.rows if row_id == sid]
                    if not owners:
                        return 404, dict(detail='Not Found')
                    assert len(owners) == 1, owners
                    data = dict(zip(('install_id', 'profile_home'), owners[0]))
                owner = (data['install_id'], data['profile_home'])
                wire = self.runtime_wires.setdefault(owner, _FakeControlPlane())
                wire.sessions = {sid: {**item, 'metadata': {
                    k: item.get(k) for k in ('model_config', 'session_key', 'chat_id', 'user_id', 'created_source')
                }} for (key, sid), item in self.physical.rows.items() if key == owner}
                self._sync_runtime_messages(owner, wire)
                request = httpx.Request(method, 'http://fixture' + path, json=body)
                response = wire.handler(request)
                for sid, item in wire.sessions.items():
                    current = self.physical.rows[(owner, sid)]
                    current['runtime_generation'] = item['runtime_generation']
                    current['runtime_revision'] = item['runtime_revision']
                    current['message_count'] = item.get('message_count', 0)
                if method == 'POST' and path.endswith('/messages') and response.status_code == 201:
                    self._materialize_message(owner, response.json()['message'])
                return response.status_code, response.json()
            if path in ('/v1/coordination/runtime/admissions/read', '/v1/runtime/admissions'):
                owner = (body['install_id'], body['profile_home'])
                wire = self.runtime_wires.get(owner)
                rows = list(wire.admissions.values()) if wire else []
                for key in ('request_id', 'admission_id', 'session_id', 'principal_id'):
                    if body.get(key) is not None:
                        rows = [r for r in rows if r.get(key) == body[key]]
                return 200, dict(admissions=rows, has_more=False, next_after_seq=None)

        def _sync_runtime_messages(self, owner, wire):
            from datetime import UTC, datetime
            import json

            typed = self.typed_messages
            wire.messages = {sid: [] for sid in wire.sessions}
            wire._msg_seq = self.physical.sequence
            for key, row in self.physical.messages:
                if key != owner:
                    continue
                message = dict(row, channel='chat', message_uid=f"u_{row['id']}",
                               created_at=datetime.fromtimestamp(row['timestamp'], UTC).isoformat(),
                               attachments=[], metadata={'timestamp': row['timestamp']})
                message['tool_calls'] = json.loads(row['tool_calls']) if row.get('tool_calls') else None
                if (owner, row['id']) in typed:
                    message = typed[(owner, row['id'])]
                wire.messages.setdefault(row['session_id'], []).append(message)

        def _materialize_message(self, owner, message):
            """Keep typed append and original-record catalogue views on the same row."""
            from datetime import datetime
            import json

            metadata = message.get('metadata') or {}
            timestamp = metadata.get('timestamp')
            if timestamp is None:
                timestamp = datetime.fromisoformat(message['created_at']).timestamp()
            content = message.get('content')
            calls = message.get('tool_calls')
            self.typed_messages[(owner, message['id'])] = message
            self.physical.sequence = message['id']
            row = dict(id=message['id'], session_id=message['session_id'],
                       role=message['role'], content=content if isinstance(content, str) else json.dumps(content),
                       tool_calls=json.dumps(calls) if calls else None,
                       tool_call_id=message.get('tool_call_id'), tool_name=message.get('tool_name'),
                       timestamp=timestamp, token_count=message.get('token_count'),
                       finish_reason=message.get('finish_reason'),
                       reasoning=metadata.get('reasoning'), reasoning_details=metadata.get('reasoning_details'),
                       in_active_context=1, api_content=None)
            self.physical.messages.append((owner, row))

        def metadata_route(self, method, path, body):
            if path.startswith('/v1/coordination/state-meta'):
                owner = (body['install_id'], body['profile_home'])
                state = self.owners[owner]
                entries = state['graph']['metadata']['entries']
                if path.endswith('/snapshot/read'):
                    return 200, dict(revision=state['clocks']['metadata'], entries=[r.copy() for r in entries])
                if path.endswith('/snapshot/replace'):
                    if body['expected_revision'] != state['clocks']['metadata']:
                        return 409, {'detail': {'reason': 'revision_conflict'}}
                    state['graph']['metadata']['entries'] = [r.copy() for r in body['entries']]
                    state['clocks']['metadata'] += 1
                    return 200, dict(revision=state['clocks']['metadata'])
                key = body.get('key')
                current = next((r for r in entries if r['key'] == key), None)
                if method == 'GET':
                    if path.endswith('/prefix'):
                        return 200, {'entries': [r.copy() for r in entries if r['key'].startswith(body['prefix'])]}
                    return 200, {'value': current['value'] if current else None}
                if path.endswith('/replace') and (current['value'] if current else None) != body['expected']:
                    return 200, {'replaced': False}
                if current is None:
                    entries.append(dict(key=key, value=body['value']))
                else:
                    current['value'] = body['value']
                self.owners[owner]['clocks']['metadata'] += 1
                return 200, {'replaced': True} if path.endswith('/replace') else {'ok': True}

        def _materialize_targets(self, body):
            # The server's graph write owns the original session row as well as
            # its binding. Keep both views coherent in this loopback consumer fixture.
            from tests.persistence.aurora.cell_codec import row
            import json

            owner = (body['install_id'], body['profile_home'])
            authority = self.owners[owner]['graph']['authority']
            routes = {r['session_key']: json.loads(r['entry_json']) for r in authority['routing']}
            for target in authority['targets']:
                sid = target['session_id']
                entry = routes.get(target['route'], {})
                origin = entry.get('origin') or {}
                values = dict(source=target['source'], session_key=target['route'],
                              title=target['title'], started_at=target['started_at'],
                              parent_session_id=target['parent_session_id'],
                              ended_at=target['ended_at'], end_reason=target['end_reason'],
                              chat_id=origin.get('chat_id'), user_id=origin.get('user_id'),
                              hidden=int(target['source'] == 'bot_room'), profile_name='default')
                current = self.physical.rows.setdefault((owner, sid), row(sid, len(self.physical.rows) + 1,
                    runtime_revision=0, runtime_generation=0))
                current.update(values)

    module.StartupState = ShellState
    return module
