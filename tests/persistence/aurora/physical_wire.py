"""Controlled physical wire for public selector tests, not a server oracle.

Original-server transaction correctness is qualified independently against PG.
This double supplies the supported original-record envelopes and checks that
public clients actually select physical routes rather than label projections.
"""
from __future__ import annotations

import copy
import hashlib
import json
from pathlib import Path

from tests.persistence.aurora.test_binding_original_cells import tagged
from tests.persistence.aurora.test_session_records_physical import row


def prepare_home(cp):
    from hermes_constants import get_default_hermes_root

    root = get_default_hermes_root(home=cp.home)
    root.mkdir(parents=True, exist_ok=True)
    cp.home.mkdir(parents=True, exist_ok=True)
    (root / 'install_id').write_text('a' * 32 + '\n')
    cp.physical = PhysicalWire(cp)


class PhysicalWire:
    def __init__(self, cp, *, install_id='a' * 32):
        self.cp = cp
        self.install_id = install_id
        self.rows = {}
        self.messages = []
        self.epochs = {}
        self.clocks = dict(metadata=0, authority=0, ledger=0, workers=0)
        self.sequence = 0

    @staticmethod
    def digest(value):
        return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True,
            separators=(',', ':'), allow_nan=False).encode()).hexdigest()

    def original(self, owner):
        rows = [item for (key, _), item in self.rows.items() if key == owner]
        return dict(sessions=[{k: tagged(v) for k, v in item.items()} for item in rows],
            messages=[dict(session_id=m['session_id'], timestamp=tagged(m['timestamp']))
                      for key, m in self.messages if key == owner], receipts=[], routing=[])

    def transcript(self, owner):
        return dict(original=self.original(owner), messages=[{k: tagged(v) for k, v in m.items()}
            for key, m in self.messages if key == owner], sequence=self.sequence)

    def dispatch(self, method, path, body):
        if not path.startswith('/v1/coordination/') and not (method == 'PUT' and path.startswith('/v1/sessions/')):
            return None
        from urllib.parse import unquote
        from persistence.aurora.coordination_cp.original_cells import scalar

        data = body.get('physical_owner', body)
        assert data['install_id'] == self.install_id
        assert Path(data['profile_home']).is_absolute()
        owner = (data['install_id'], data['profile_home'])
        if path.endswith('/runtime/latest'):
            epoch = self.epochs.get(owner, 1)
            return 200, dict(epoch=epoch, revision=self.clocks['authority'], instance_id='fixture')
        if path.endswith('/runtime/epochs'):
            epoch = self.epochs.get(owner, 1) + 1
            self.epochs[owner] = epoch
            self.clocks['authority'] += 1
            return 200, dict(epoch=epoch, revision=self.clocks['authority'], instance_id=body['instance_id'])
        if method == 'PUT':
            sid = unquote(path[len('/v1/sessions/'):].removesuffix('/ensure'))
            key = (owner, sid)
            if key not in self.rows:
                meta = body.get('metadata', {})
                item = row(sid, len(self.rows) + 1, profile_name=body['profile_name'],
                    source=body['source'], created_source=meta.get('created_source'),
                    model=body.get('model'), cwd=body.get('cwd'), system_prompt=meta.get('system_prompt'),
                    message_count=0, tool_call_count=0, transcript_revision=0)
                self.rows[key] = item
            return 200, dict(session=dict(id=sid, state_version=1))
        if '/sessions/listing/v1/' in path or path.endswith('/sessions/listing/v2/metadata/page'):
            from tests.persistence.aurora.listing_wire import respond
            return 200, respond(path, body, self.original(owner), self.transcript(owner)['messages'])
        if '/records/hydrated/' in path:
            value = self.original(owner)
            if 'session_id' in body:
                value['sessions'] = [r for r in value['sessions'] if scalar(r['id']) == body['session_id']]
            return 200, value | dict(prompts=[], prompt_revision=0)
        if path.endswith('/original-cells/catalog/read'):
            from persistence.aurora._worker_graph_rows import TABLES
            from persistence.aurora.coordination_cp.profile_graph import EXTRA_TABLES

            transcript = self.transcript(owner)
            transcript['original'].update(prompts=[], prompt_revision=0)
            source = dict(transcript=transcript,
                ledger={t.label: [] for t in TABLES if t.domain == 'ledger'},
                topics={t.label: [] for t in EXTRA_TABLES if t.domain == 'topics'}, topics_revision=0)
            return 200, dict(source=source, revisions=copy.deepcopy(self.clocks), cut=self.digest(source))
        if path.endswith('/original-cells/records/read'):
            return 200, self.original(owner)
        if path.endswith('/transcript/read') or path.endswith('/transcript/catalog/read'):
            source = self.transcript(owner)
            return 200, dict(source=source, revisions=copy.deepcopy(self.clocks), cut=self.digest(source))
        if path.endswith('/transcript/edit/read'):
            source = dict(transcript=self.transcript(owner),
                workers={k: [] for k in ('executions', 'receipts', 'turn_leases', 'compression_locks', 'handoffs')},
                native_lease=None)
            return 200, dict(source=source, revisions=copy.deepcopy(self.clocks), cut=self.digest(source))
        if path.endswith('/transcript/edit/replace'):
            sid = body['session_id']
            self.rows[(owner, sid)] = {k: scalar(v) for k, v in body['session'].items()}
            self.messages = [(key, m) for key, m in self.messages if key != owner or m['session_id'] != sid]
            self.messages.extend((owner, {k: scalar(v) for k, v in m.items()}) for m in body['messages'])
            self.messages.sort(key=lambda pair: pair[1]['id'])
            self.sequence = body['sequence']
            self.clocks['authority'] += 1
            return 200, dict(revisions=copy.deepcopy(self.clocks))
        raise AssertionError('Unsupported physical test wire ' + method + ' ' + path)
