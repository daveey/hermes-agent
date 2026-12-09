"""Owned-lineage batches over real owner-fenced HTTP, including paginated membership."""
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace

import pytest

from tests.persistence.aurora.conditional_peer import missing_conditional

from hermes_cli.control_plane import ControlPlaneClient
from persistence import ProfileScope
from persistence.aurora._base import Context
from persistence.aurora._lineage import AuroraLineage
from persistence.aurora._transport import AuroraTransport
from persistence.aurora.coordination_cp.transaction import Owner
from persistence.core.errors import AuthorityRefusal
from tests.persistence.aurora import listing_wire
from tests.persistence.aurora.test_session_records_physical import row, wire

RECORDS = '/v1/coordination/runtime/sessions/original-cells/records/read'


@pytest.fixture
def peer(tmp_path):
    home = tmp_path / 'physical'
    state = SimpleNamespace(rows=[row('root', 1, end_reason='compression'),
        row('tip', 2, parent_session_id='root'), row('alternate', 3, parent_session_id='root')],
        requests=[], refuse=False)

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
            if missing_conditional(self, body, state):
                return
            state.requests.append((self.path, body))
            assert self.headers['Authorization'] == 'Bearer fixture-token'
            assert body['install_id'] == 'b'*32 and body['profile_home'] == str(home)
            if self.path == listing_wire.METADATA_PATH:
                status, payload = 200, listing_wire.respond(self.path, body, wire(state.rows))
            else:
                assert self.path == RECORDS
                status, payload = ((409, {'detail': {'reason': 'permission_denied'}}) if state.refuse
                                   else (200, wire(state.rows)))
            data = json.dumps(payload).encode()
            self.send_response(status)
            self.send_header('Content-Type', 'application/json')
            self.send_header('Content-Length', str(len(data)))
            self.end_headers()
            self.wfile.write(data)

    server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
    thread = threading.Thread(target=server.serve_forever, kwargs={'poll_interval': .01})
    thread.start()
    transport = AuroraTransport(client=ControlPlaneClient(f'http://127.0.0.1:{server.server_port}', token='fixture-token'))
    state.repo = AuroraLineage(Context(transport, ProfileScope(profile_dir=home, name='not-owner'), False,
                                     coordination_owner=Owner('b'*32, str(home))))
    try:
        yield state
    finally:
        transport.close()
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)
        assert not thread.is_alive()


def test_batch_shares_complete_observations_and_never_inverts_fork_lineage(peer):
    peer.rows += [row(f's{i:04}', i+10) for i in range(1010)]
    peer.rows += [row('branch', 2000, parent_session_id='root', model_config='{"_branched_from":"root"}',
                      end_reason='compression'), row('branch-tip', 2001, parent_session_id='branch')]
    ids = ['root', 'tip', 'alternate', 'branch', 'branch-tip', 'missing', 'tip']
    expected = {sid: peer.repo.lineage(sid) for sid in ids if sid != 'missing'}
    peer.requests.clear()
    assert peer.repo.owned_lineages(ids) == expected
    assert [p for p, _ in peer.requests] == [listing_wire.METADATA_PATH]*2 + [RECORDS]
    assert expected['branch'] == ('branch',)
    assert expected['branch-tip'] == ('branch', 'branch-tip')
    expected_tips = {sid: peer.repo.tip(sid) for sid in ids}
    peer.requests.clear()
    assert peer.repo.tips(ids) == expected_tips
    assert [p for p, _ in peer.requests] == [listing_wire.METADATA_PATH]*2
    peer.requests.clear()
    assert peer.repo.owned_lineages([]) == {}
    assert peer.requests == []
    peer.rows = [r for r in peer.rows if r['id'] != 'tip']
    assert 'tip' not in peer.repo.owned_lineages(ids)


def test_no_members_means_no_lineage_read_and_failure_cannot_return_partial_batch(peer):
    assert peer.repo.owned_lineages(['foreign']) == {}
    assert [p for p, _ in peer.requests] == [listing_wire.METADATA_PATH]
    peer.refuse = True
    with pytest.raises(AuthorityRefusal, match='permission_denied'):
        peer.repo.owned_lineages(['root', 'tip'])
