"""Real HTTP traversal, legacy compatibility, and atomic malformed-cut refusal."""
import copy
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace

import pytest

from tests.persistence.aurora.conditional_peer import missing_conditional

from hermes_cli.control_plane import ControlPlaneClient
from persistence.aurora._transport import AuroraTransport
from persistence.aurora.coordination_cp.session_records import SessionRecords
from persistence.aurora.coordination_cp.session_hydration import HydratedSessionRecords
from persistence.aurora.coordination_cp.transaction import Owner
from persistence.core.errors import AuthorityRefusal, PersistenceError
from tests.persistence.aurora.test_session_records_physical import row, wire

ROOT = '/v1/coordination/runtime/sessions/original-cells/records/'
SECTIONS = ('sessions','messages','receipts','routing','prompts')


@pytest.fixture
def peer():
    state = SimpleNamespace(data=wire([row('sid')]), requests=[], legacy=False, mutate=None)

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
            if missing_conditional(self, body, state):
                return
            state.requests.append((self.path, body))
            assert body['install_id'] == 'b'*32 and body['profile_home'] == '/physical/home'
            assert self.headers['Authorization'] == 'Bearer fixture-token'
            status = 200
            if not self.path.endswith('pages/read'):
                if state.legacy:
                    payload = state.data
                else:
                    status, payload = 409, {'detail': {'reason':'storage_unavailable'}}
            else:
                hydrated = '/hydrated/' in self.path
                sections = SECTIONS if hydrated else SECTIONS[:-1]
                section = body.get('cursor', {}).get('section', 'sessions')
                after = body.get('cursor', {}).get('after')
                # Fixtures choose simple monotone IDs; CP itself has PG keyset proofs.
                start = 0 if after is None else int(after.removeprefix('s'))+1 if section == 'sessions' else after+1
                rows = state.data[section][start:start+1000]
                following = ({'section':section, 'after':f's{start+len(rows)-1:05}' if section == 'sessions' else start+len(rows)-1}
                             if rows else {'section':sections[sections.index(section)+1], 'after':None}
                             if section != sections[-1] else None)
                data = {key:rows if key == section else [] for key in sections}
                if hydrated:
                    data['prompt_revision'] = 7
                payload = dict(protocol='original-cells-page-v1', cut_id='a'*64, section=section,
                               next_cursor=following, data=data)
                if state.mutate:
                    state.mutate(payload, body)
            encoded = json.dumps(payload).encode()
            self.send_response(status)
            self.send_header('Content-Type','application/json')
            self.send_header('Content-Length',str(len(encoded)))
            self.end_headers()
            self.wfile.write(encoded)

    server = ThreadingHTTPServer(('127.0.0.1',0), Handler)
    thread = threading.Thread(target=server.serve_forever, kwargs={'poll_interval':.01})
    thread.start()
    transport = AuroraTransport(client=ControlPlaneClient(f'http://127.0.0.1:{server.server_port}', token='fixture-token'))
    state.ctx = SimpleNamespace(transport=transport, coordination_owner=Owner('b'*32,'/physical/home'))
    try:
        yield state
    finally:
        transport.close()
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)
        assert not thread.is_alive()


def test_legacy_small_owner_keeps_single_page_and_never_negotiates(peer):
    peer.legacy = True
    assert SessionRecords(peer.ctx,'sid').list_row('sid').session_id == 'sid'
    assert [path for path, _ in peer.requests] == [ROOT+'read']
    assert [path for path, _ in peer.conditional_requests] == [ROOT+'conditional/read']
    assert peer.conditional_requests[0][1]['token'] is None


def test_large_owner_pages_more_than_old_caps_and_preserves_global_order(peer):
    peer.data = wire([row(f's{i:05}', -i) for i in range(10003)])
    peer.data['messages'] = [dict(session_id='s0',timestamp=['real','-0x0.0p+0']) for _ in range(100007)]
    actual = SessionRecords(peer.ctx,'s0')
    assert len(actual.rows) == 10003
    assert list(actual.rows) == [f's{i:05}' for i in reversed(range(10003))]
    assert actual.list_row('s00000').session_id == 's00000'
    continuations = [body for path, body in peer.requests if path.endswith('pages/read')][1:]
    assert all(body['cut_id'] == 'a'*64 and 'cursor' in body for body in continuations)
    assert sum(path == ROOT+'read' for path, _ in peer.requests) == 1


def test_hydrated_owner_catalog_joins_prompts_only_after_complete_cut(peer):
    peer.data = wire([row('s0',system_prompt_hash='hash',system_prompt='inline')])
    peer.data['prompts'] = [dict(source_row_order=-1,hash=['text','hash'],prompt=['text','raw\x00body'])]
    actual = HydratedSessionRecords(peer.ctx)
    assert actual.rows['s0']['system_prompt'] == 'inline'
    assert actual.prompts[('str','hash')] == 'raw\x00body'
    assert peer.requests[0][0] == ROOT+'hydrated/catalog/read'
    assert all(path == ROOT+'hydrated/pages/read' for path,_ in peer.requests[1:])


@pytest.mark.parametrize('damage', ['cut','cursor','version','section','keys','other_rows','early_end','duplicate'])
def test_malformed_or_changed_pages_publish_nothing_and_do_not_restart(peer, damage):
    peer.data = wire([row(f's{i:05}', i) for i in range(1001)])
    def mutate(payload, body):
        if 'cursor' not in body:
            return
        if damage == 'cut': payload['cut_id'] = 'b'*64
        elif damage == 'cursor': payload['next_cursor'] = body['cursor']
        elif damage == 'version': payload['protocol'] = 'v2'
        elif damage == 'section': payload['section'] = 'receipts'
        elif damage == 'keys': payload['data']['unknown'] = []
        elif damage == 'other_rows': payload['data']['receipts'] = [{}]
        elif damage == 'early_end': payload['next_cursor'] = None
        elif payload['data']['sessions']:
            payload['data']['sessions'][0] = copy.deepcopy(peer.data['sessions'][0])
    peer.mutate = mutate
    with pytest.raises(PersistenceError):
        SessionRecords(peer.ctx,'s0')
    assert sum(path == ROOT+'read' for path,_ in peer.requests) == 1
