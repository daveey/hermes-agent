#!/usr/bin/env python3
"""Exercise API documents through real CP HTTP against a disposable prepared owner.

Run only against an isolated loopback CP backed by disposable PostgreSQL. The
caller supplies the existing owner home and fixture bearer configuration. This
probe never creates a physical/coordination scope or imports historical state.
"""
from __future__ import annotations

import argparse
import json
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import sys
import threading
from urllib.parse import urlsplit
import uuid


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--url', required=True)
    parser.add_argument('--home', required=True, type=Path)
    args = parser.parse_args()
    url = urlsplit(args.url)
    if url.scheme != 'http' or url.hostname not in {'127.0.0.1', '::1'}:
        parser.error('only an isolated loopback CP is permitted')
    if not args.home.is_absolute() or not (args.home / 'install_id').is_file():
        parser.error('supply an absolute, already prepared disposable owner home')

    # A connection prohibition, not an engine import or SQLite implementation.
    def prohibit_local_engine(event, values):
        if event == 'sqlite3.connect':
            raise AssertionError('API-store qualification opened a local engine')
    sys.addaudithook(prohibit_local_engine)

    from gateway.platforms.api_server_response_store import ResponseStore
    from gateway.platforms.api_server_run_idempotency import RunIdempotencyStore
    from persistence.aurora._transport import AuroraTransport
    from persistence.aurora.coordination_cp import document
    from persistence.aurora.coordination_cp.document import CPDocument

    # Explicit destination wins over inherited CP URL aliases. Authentication is
    # still resolved by the standard client; never print its bearer material.
    document.AuroraTransport = lambda: AuroraTransport(base_url=args.url)
    prefix = 'api.smoke.' + uuid.uuid4().hex
    handles = []
    def runs():
        store = RunIdempotencyStore(document=CPDocument(args.home, prefix + '.runs', {'rows': []}))
        handles.append(store)
        return store
    try:
        contenders = [runs(), runs()]
        barrier = threading.Barrier(2)
        def reserve(index):
            barrier.wait(timeout=10)
            return contenders[index].reserve('tenant', 'key', 'fp', 'run-' + str(index), {'status': 'running'})
        with ThreadPoolExecutor(2) as pool:
            outcomes = list(pool.map(reserve, range(2)))
        assert sorted(item[0] for item in outcomes) == ['created', 'reused'], outcomes
        run_id = outcomes[0][1]['run_id']
        assert outcomes[1][1]['run_id'] == run_id
        assert contenders[0].lookup('other-tenant', 'key', 'fp') == ('missing', None)
        contenders[0].update_status(run_id, {'status': 'completed', 'output': 'done'})
        assert runs().status_for_run('tenant', run_id)['status']['output'] == 'done'
        initial = {'responses': {}, 'conversations': {}, 'keys': {}}
        responses = ResponseStore(document=CPDocument(args.home, prefix + '.responses', initial))
        handles.append(responses)
        # Large high-entropy-ish text, Unicode and JSON-escaped NUL round trip.
        payload = ''.join(uuid.uuid4().hex for _ in range(32768)) + '\u96ea\x00'
        assert responses.bind_request_key('idem:key', 'fp', model='accepted')
        responses.put('idem:key', {'response': {'id': 'response-smoke'}, 'body': payload})
        reopened = ResponseStore(document=CPDocument(args.home, prefix + '.responses', initial))
        handles.append(reopened)
        assert reopened.get('idem:key')['body'] == payload
        assert reopened.request_model('idem:key', 'replacement') == 'accepted'
        assert reopened.delete('response-smoke')
        assert reopened.get('idem:key') is None
        print(json.dumps({'passed': True, 'transport': 'real CP HTTP / PostgreSQL',
                          'reservation_contenders': len(contenders), 'payload_characters': len(payload),
                          'sqlite_connections': 0}))
    finally:
        for handle in reversed(handles):
            handle.close()


if __name__ == '__main__':
    main()
