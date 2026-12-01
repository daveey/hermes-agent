"""Aurora parks write their escalation deadline and an honored wake; the census reads them back (t_98fddbcad25344d6)."""
from __future__ import annotations

from datetime import UTC, datetime
import json
from copy import deepcopy
import re

import pytest

from hermes_cli import aurora_actionability_stamp as stamp
from hermes_cli import aurora_kanban as ak
from hermes_cli import kanban_actionability_aurora as aurora
from hermes_cli.kanban_actionability import project


def _epoch(text: str) -> int:
    return int(datetime.fromisoformat(text).timestamp())


def _time_phrase(question) -> str | None:
    """owning_session.normalize_block_intent: a human/time block naming SCHEDULED_UNTIL=<iso> is a timer wait."""
    m = re.search(r'SCHEDULED_UNTIL=(\S+?Z)', str(question or ''))
    return m.group(1) if m else None


class StatefulCP(ak.AuroraKanbanClient):
    """A control plane that keeps cards and shallow-merges PATCHed metadata, as /v1/cards does."""

    def __init__(self, *, status: str = 'running', fail_metadata: bool = False, done: tuple = (),
                 lease_card: bool = True) -> None:
        super().__init__('http://127.0.0.1:8780', api_token='tok-local')
        self.fail_metadata = fail_metadata
        self.done = set(done)
        self.lease_card = lease_card
        self.calls: list[tuple[str, str, dict | None]] = []
        self.cards: dict[str, dict] = {'t_park': {
            'id': 't_park', 'version': 1, 'status': status, 'lane': 'default', 'assignee': 'default', 'current_run_id': 'run-1',
            'created_at': '2026-12-01T00:00:00+00:00', 'metadata': {'aurora_native': True, 'keep': 1}}}

    def _request(self, method, path, *, query=None, body=None):  # type: ignore[override]
        self.calls.append((method, path, dict(body) if body else None))
        parts = path.split('/')
        if method == 'POST' and path == '/v1/cards':
            cid = 't_new'
            # routes/cards.py create_card: a ready/todo card with an open parent lands blocked/dependency.
            status, kind = body.get('status', 'ready'), body.get('block_kind')
            blocked_at = datetime.now(UTC).isoformat() if status == 'blocked' else None
            if status in ('ready', 'todo') and set(body.get('depends_on') or ()) - self.done:
                status, kind, blocked_at = 'blocked', 'dependency', datetime.now(UTC).isoformat()
            meta = dict(body.get('metadata') or {})
            if status == 'blocked' and (until := _time_phrase(body.get('blocking_question'))):
                # routes/cards.py create_card: a blocked create with a time phrase lands as a timed park.
                status, kind, blocked_at = 'scheduled', None, None
                meta.update(scheduled_until=until, schedule_reason=body.get('blocking_question'))
            self.cards[cid] = {'id': cid, 'version': 1, 'status': status, 'lane': 'default', 'assignee': body.get('assignee'),
                               'metadata': meta, 'block_kind': kind,
                               'blocking_question': body.get('blocking_question'), 'blocked_at': blocked_at,
                               'created_at': '2026-12-01T00:00:00+00:00'}
            return {'created': True, 'card': deepcopy(self.cards[cid])}
        if method == 'POST' and path.endswith('/comments'):
            return {'comment': {'id': 1}}
        if method == 'POST' and path.startswith('/v1/leases/') and path.endswith('/block'):
            c = self.cards['t_park']
            if until := _time_phrase(body['question']):
                # leases.py block_run: a time-phrase block is released into a scheduled park.
                c.update(status='scheduled', block_kind=None, blocking_question=None, current_run_id=None,
                         blocked_at=None)
                c['metadata'].update(scheduled_until=until, schedule_reason=body['question'])
                c['version'] += 1
                return {'ok': True, 'card': deepcopy(c)} if self.lease_card else {'ok': True}
            c.update(status='blocked', block_kind=body['block_kind'], blocking_question=body['question'],
                     current_run_id=None, blocked_at=datetime.now(UTC).isoformat())
            c['version'] += 1
            return {'card': deepcopy(c)} if self.lease_card else {'ok': True}
        if method == 'POST' and path.endswith('/dependencies'):
            # routes/cards.py add_dependency: an open prerequisite blocks a ready/todo dependent (card_id).
            c = self.cards[parts[3]]
            if body['child_id'] not in self.done and c['status'] in ('ready', 'todo'):
                c.update(status='blocked', block_kind='dependency', blocked_at=datetime.now(UTC).isoformat())
            return {'card': deepcopy(c)}
        if method == 'POST' and path.endswith('/schedule'):
            c = self.cards[parts[3]]
            c.update(status='scheduled', current_run_id=None)
            c['metadata'].update(body.get('metadata') or {})
            return {'ok': True, 'card': dict(c)}
        if method == 'PATCH':
            c = self.cards[parts[3]]
            if body.get('expected_version', c['version']) != c['version']:
                raise ak.AuroraKanbanError(409, 'card_version_conflict')
            if 'metadata' in body and self.fail_metadata and set(body) <= {'actor', 'metadata', 'expected_version'}:
                raise ak.AuroraKanbanError(503, 'down')
            for k, v in body.items():
                if k == 'metadata':
                    c['metadata'].update(v)
                elif k not in ('actor', 'expected_version'):
                    c[k] = v
            if body.get('status') == 'blocked' and (until := _time_phrase(body.get('blocking_question'))):
                c['status'] = 'scheduled'  # routes/cards.py patch_card: the same normalization
                c['metadata'].update(scheduled_until=until, schedule_reason=body.get('blocking_question'))
            elif body.get('status') == 'blocked':
                c['blocked_at'] = datetime.now(UTC).isoformat()
            c['version'] += 1
            return {'card': deepcopy(c), 'actionability_fence_version': 1}
        if method == 'GET' and path.startswith('/v1/cards/'):
            return {'card': deepcopy(self.cards[parts[3]]), 'actionability_fence_version': 1,
                    'runs': [], 'comments': [], 'dependencies': []}
        raise AssertionError(f'unexpected {method} {path}')


ENV = {'HERMES_AURORA_KANBAN': '1', 'HERMES_AURORA_CP_URL': 'http://127.0.0.1:8780',
       'HERMES_CONTROL_PLANE_CARD_ID': 't_park', 'HERMES_CONTROL_PLANE_RUN_ID': 'run-1',
       'HERMES_CONTROL_PLANE_LEASE_TOKEN': 'lease-1'}


def _row(card: dict, now: int) -> dict:
    deps = [{'task_id': 't_parent', 'status': 'running', 'owner': {'kind': 'assignee', 'refs': ['default']},
             'evidence_state': 'known', 'trigger': 't_parent: done'}] if card['status'] == 'todo' else []
    return project(aurora.facts(card, deps=deps, deps_unknown=False, now=now), now=now)


def _dispatch(cp, tool, args, env=ENV):
    return json.loads(ak.try_tool_dispatch(tool, args, client=cp, env=env) or '{}')


@pytest.mark.parametrize('args', [
    {'reason': 'wait on PR probe', 'wake_check': 'hermes --run-module hermes_cli.kanban_pr_wake https://x/pull/1'},
    {'reason': 'wait on card', 'wake_check': 'hermes kanban wait-check task t_abc123 --until done'},
    {'reason': 'plain wait'},
])
def test_schedule_without_clock_gets_backstop_and_deadline(args):
    """The 20 scheduled_wake_missing rows: probe/card/plain parks with no clock of their own."""
    cp = StatefulCP()
    before = int(datetime.now(UTC).timestamp())
    _dispatch(cp, 'kanban_schedule', {'task_id': 't_park', **args})
    card = cp.cards['t_park']
    meta = card['metadata']
    assert meta['aurora_native'] is True and meta['keep'] == 1
    wake = _epoch(meta['scheduled_until'])
    assert before + stamp.WAKE_BACKSTOP_S <= wake <= before + stamp.WAKE_BACKSTOP_S + 5
    assert meta[stamp.KEY]['deadline_at'] == wake + stamp.SCHEDULE_GRACE_S
    patches = [b for m, _, b in cp.calls if m == 'PATCH']
    assert len(patches) == 1 and patches[0]['status'] == 'scheduled'  # one write: status, wake and deadline together
    row = _row(card, before)
    assert 'scheduled_wake_missing' not in row['violations']
    assert 'escalation_deadline_missing' not in row['violations']
    assert row['escalation']['at'] == wake + stamp.SCHEDULE_GRACE_S


def test_schedule_keeps_its_own_clock():
    cp = StatefulCP()
    _dispatch(cp, 'kanban_schedule', {'task_id': 't_park', 'reason': 'r', 'until': '2026-12-02T03:00:00Z'})
    meta = cp.cards['t_park']['metadata']
    assert meta['scheduled_until'] == '2026-12-02T03:00:00Z'
    assert meta[stamp.KEY]['deadline_at'] == _epoch('2026-12-02T03:00:00Z') + 600


def test_cli_schedule_gets_backstop_and_deadline(monkeypatch):
    import argparse
    monkeypatch.setenv('HERMES_AURORA_KANBAN', '1')
    cp = StatefulCP()
    assert ak.try_cli_dispatch('schedule', argparse.Namespace(task_id='t_park', reason=['r'], wake_check='probe', every=None,
                                                       until=None, json=True), client=cp) == 0
    patch = next(b for m, _, b in cp.calls if m == 'PATCH')
    assert patch['status'] == 'scheduled' and patch['metadata']['scheduled_until']
    assert patch['metadata'][stamp.KEY]['status'] == 'scheduled'


@pytest.mark.parametrize('lease', [True, False])
def test_block_stamps_admin_review_deadline(lease):
    cp = StatefulCP()
    env = ENV if lease else {k: v for k, v in ENV.items() if 'LEASE' not in k and 'RUN_ID' not in k}
    now = int(datetime.now(UTC).timestamp())
    _dispatch(cp, 'kanban_block', {'task_id': 't_park', 'reason': 'Need a decision'}, env=env)
    card = cp.cards['t_park']
    assert card['status'] == 'blocked'
    rec = card['metadata'][stamp.KEY]
    assert rec['policy'] == 'blocked-admin-review-v1' and now + 86400 <= rec['deadline_at'] <= now + 86405
    assert any('/leases/' in p for _, p, _ in cp.calls) is lease
    row = _row(card, now)
    assert 'escalation_deadline_missing' not in row['violations'] and row['escalation']['at'] == rec['deadline_at']


def test_continue_probe_park_gets_backstop_and_deadline():
    cp = StatefulCP()
    out = _dispatch(cp, 'kanban_continue', {'checkpoint': 'c', 'wake_check': 'gh pr checks 1'})
    assert out['ok'] is True and out['wake_at']
    sched = next(b for _, p, b in cp.calls if p.endswith('/schedule'))
    assert sched['scheduled_until'] == out['wake_at']
    now = int(datetime.now(UTC).timestamp())
    assert now + stamp.WAKE_BACKSTOP_S - 10 <= _epoch(out['wake_at']) <= now + stamp.WAKE_BACKSTOP_S
    card = cp.cards['t_park']
    assert card['metadata']['scheduled_until'] == out['wake_at']
    assert card['metadata'][stamp.KEY]['deadline_at'] == _epoch(out['wake_at']) + 600
    row = _row(card, _epoch(out['wake_at']) - 3600)
    assert not {'scheduled_wake_missing', 'escalation_deadline_missing'} & set(row['violations'])


@pytest.mark.parametrize('mode', ['lease_block', 'patch_block', 'link'])
@pytest.mark.parametrize('via_cli', [False, True])
@pytest.mark.parametrize('new_status', ['scheduled', 'blocked'])
def test_delayed_block_or_link_reply_cannot_overwrite_a_newer_park(mode, via_cli, new_status, monkeypatch):
    import argparse

    class ReparkCP(StatefulCP):
        def _request(self, method, path, *, query=None, body=None):
            result = super()._request(method, path, query=query, body=body)
            is_transition = (method == 'POST' and path.endswith(('/block', '/dependencies'))) or (
                method == 'PATCH' and body.get('status') == 'blocked')
            if is_transition:
                # Commit B while A's transition response (and its exact version) is still in flight.
                self.new_wake = int(datetime.now(UTC).timestamp()) + 7200
                self.new_record = stamp.policy(new_status, kind='scheduled', now=self.new_wake - 7200,
                                               wake_at=self.new_wake)
                c = self.cards['t_park']
                c.update(status=new_status, version=c['version'] + 1)
                c['metadata'].update(scheduled_until=stamp.iso(self.new_wake),
                                     actionability_deadline=self.new_record)
            return result

    cp = ReparkCP(status='ready' if mode == 'link' else 'running')
    if via_cli:
        monkeypatch.setenv('HERMES_AURORA_KANBAN', '1')
        args = (argparse.Namespace(parent_id='t_parent', child_id='t_park', json=True) if mode == 'link' else
                argparse.Namespace(task_id='t_park', reason=['decision'], kind='human', json=True))
        assert ak.try_cli_dispatch('link' if mode == 'link' else 'block', args, client=cp) == 0
    elif mode == 'link':
        _dispatch(cp, 'kanban_link', {'parent_id': 't_parent', 'child_id': 't_park'})
    else:
        env = ENV if mode == 'lease_block' else {k: v for k, v in ENV.items() if 'LEASE' not in k and 'RUN_ID' not in k}
        _dispatch(cp, 'kanban_block', {'task_id': 't_park', 'reason': 'decision'}, env=env)
    c = cp.cards['t_park']
    assert c['metadata'][stamp.KEY] == cp.new_record
    assert stamp.read(c, c['metadata']) == cp.new_record['deadline_at']


@pytest.mark.parametrize('args', [{'resume_after_seconds': 1200}, {'wake_check': 'probe'}])
def test_continue_cannot_overwrite_a_newer_park(args):
    class ReparkCP(StatefulCP):
        def _request(self, method, path, *, query=None, body=None):
            result = super()._request(method, path, query=query, body=body)
            if method == 'POST' and path.endswith('/schedule'):
                # The first park committed and released the run; another actor parks before its reply arrives.
                self.new_wake = _epoch(body['scheduled_until']) + 3600
                self.new_record = stamp.policy('scheduled', kind='scheduled', now=self.new_wake - 100,
                                               wake_at=self.new_wake)
                self.cards['t_park']['metadata'].update(
                    scheduled_until=stamp.iso(self.new_wake), actionability_deadline=self.new_record)
            return result

    cp = ReparkCP()
    assert _dispatch(cp, 'kanban_continue', {'checkpoint': 'c', **args})['ok'] is True
    meta = cp.cards['t_park']['metadata']
    assert meta['scheduled_until'] == stamp.iso(cp.new_wake)
    assert meta[stamp.KEY] == cp.new_record
    assert not any(method == 'PATCH' for method, _, _ in cp.calls)


@pytest.mark.parametrize('version', [None, True, -1, '1', 1.0])
def test_stamp_without_exact_transition_version_never_writes(version):
    cp = StatefulCP()
    assert stamp.stamp(cp, 't_park', 'blocked', kind='blocked', actor='a', now=NOW,
                       expected_version=version) is None
    assert cp.calls == []


@pytest.mark.parametrize('capability', [None, True, '1', 2, 0])
def test_stamp_requires_advertised_cas_before_any_write(capability):
    class OldCP(StatefulCP):
        def _request(self, method, path, *, query=None, body=None):
            result = super()._request(method, path, query=query, body=body)
            if method == 'GET':
                result['actionability_fence_version'] = capability
            return result

    cp = OldCP()
    assert stamp.stamp(cp, 't_park', 'blocked', kind='blocked', actor='a', now=NOW,
                       expected_version=1) is None
    assert [m for m, _, _ in cp.calls] == ['GET']
    assert stamp.KEY not in cp.cards['t_park']['metadata']


@pytest.mark.parametrize('status', [409, 503])
def test_stamp_failed_capability_read_does_not_write_or_retry(status):
    class UnavailableCP(StatefulCP):
        def _request(self, method, path, *, query=None, body=None):
            assert method == 'GET'
            self.calls.append((method, path, body))
            raise ak.AuroraKanbanError(status, 'unavailable')

    cp = UnavailableCP()
    assert stamp.stamp(cp, 't_park', 'blocked', kind='blocked', actor='a', now=NOW,
                       expected_version=1) is None
    assert len(cp.calls) == 1


def test_stamp_is_fixed_to_transition_time_not_response_time(monkeypatch):
    from hermes_cli import aurora_kanban_dispatch as dispatch
    cp = StatefulCP(status='blocked')
    c = cp.cards['t_park']
    c['blocked_at'] = stamp.iso(NOW)
    dispatch._stamp_landed(cp, 't_park', {'card': deepcopy(c)}, kind='blocked', actor='a')
    rec = c['metadata'][stamp.KEY]
    assert rec['stamped_at'] == NOW and rec['deadline_at'] == NOW + stamp.ADMIN_REVIEW_S
    write = next(b for m, _, b in cp.calls if m == 'PATCH')
    assert write['expected_version'] == 1


def test_stamp_cas_catches_repark_after_capability_read():
    class ReparkAtWriteCP(StatefulCP):
        def _request(self, method, path, *, query=None, body=None):
            if method == 'PATCH':
                self.cards['t_park']['version'] += 1
                self.cards['t_park']['metadata'][stamp.KEY] = {'newer': True}
            return super()._request(method, path, query=query, body=body)

    cp = ReparkAtWriteCP(status='blocked')
    assert stamp.stamp(cp, 't_park', 'blocked', kind='blocked', actor='a', now=NOW,
                       expected_version=1) is None
    assert cp.cards['t_park']['metadata'][stamp.KEY] == {'newer': True}
    assert [m for m, _, _ in cp.calls] == ['GET', 'PATCH']


def test_stamp_real_http_preserves_exact_version_and_metadata():
    from http.server import BaseHTTPRequestHandler, HTTPServer
    from threading import Thread

    requests = []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            requests.append(('GET', self.path, None))
            self.reply({'actionability_fence_version': 1, 'card': {'version': 99}})

        def do_PATCH(self):
            payload = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
            requests.append(('PATCH', self.path, payload))
            self.reply({'actionability_fence_version': 1, 'card': {}})

        def reply(self, payload):
            data = json.dumps(payload).encode()
            self.send_response(200)
            self.send_header('Content-Length', str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def log_message(self, *_args):
            pass

    server = HTTPServer(('127.0.0.1', 0), Handler)
    thread = Thread(target=server.serve_forever)
    thread.start()
    try:
        cp = ak.AuroraKanbanClient(f'http://127.0.0.1:{server.server_port}', api_token='tok-local')
        rec = stamp.stamp(cp, 't_park', 'blocked', kind='blocked', actor='agent', now=NOW,
                          expected_version=7)
        assert rec is not None
        assert [(m, p) for m, p, _ in requests] == [('GET', '/v1/cards/t_park'), ('PATCH', '/v1/cards/t_park')]
        payload = requests[1][2]
        assert payload == {'actor': 'agent', 'expected_version': 7, 'metadata': {stamp.KEY: rec}}
    finally:
        server.shutdown()
        thread.join(timeout=5)
        server.server_close()
    assert not thread.is_alive()


def test_landed_block_without_its_own_clock_cannot_invent_one():
    from hermes_cli import aurora_kanban_dispatch as dispatch
    cp = StatefulCP()
    dispatch._stamp_landed(cp, 't_park', {'card': {'status': 'blocked', 'version': 1}}, kind='blocked', actor='a')
    assert cp.calls == []


def test_continue_delayed_resume_keeps_its_own_clock():
    cp = StatefulCP()
    before = int(datetime.now(UTC).timestamp())
    out = _dispatch(cp, 'kanban_continue', {'checkpoint': 'c', 'resume_after_seconds': 1200})
    wake = _epoch(out['wake_at'])
    assert before + 1200 <= wake <= before + 1205  # not the 24 h backstop
    assert cp.cards['t_park']['metadata'][stamp.KEY]['deadline_at'] == wake + stamp.SCHEDULE_GRACE_S


def test_lease_block_reply_without_card_cannot_authorize_a_stamp():
    cp = StatefulCP(lease_card=False)
    out = _dispatch(cp, 'kanban_block', {'task_id': 't_park', 'reason': 'Need a decision'})
    assert out['ok'] is True
    assert stamp.KEY not in cp.cards['t_park']['metadata']
    assert not any(m == 'PATCH' for m, _, _ in cp.calls)


def test_stamp_writes_nothing_for_a_runnable_status():
    cp = StatefulCP()
    assert stamp.stamp(cp, 't_park', 'ready', kind='k', actor='a', now=NOW, expected_version=1) is None
    assert cp.calls == []


def test_continue_now_writes_no_deadline():
    cp = StatefulCP()
    _dispatch(cp, 'kanban_continue', {'checkpoint': 'c'})
    assert cp.cards['t_park']['status'] == 'ready' and stamp.KEY not in cp.cards['t_park']['metadata']


def test_create_with_parents_stamps_dependency_wait_but_plain_create_does_not():
    cp = StatefulCP()
    _dispatch(cp, 'kanban_create', {'title': 'child', 'parents': ['t_parent'], 'assignee': 'default'})
    rec = cp.cards['t_new']['metadata'][stamp.KEY]
    assert cp.cards['t_new']['status'] == 'blocked' and cp.cards['t_new']['block_kind'] == 'dependency'
    assert rec['status'] == 'blocked' and rec['policy'] == 'dependency-wait-v1'
    assert stamp.read(cp.cards['t_new'], cp.cards['t_new']['metadata']) == rec['deadline_at']
    row = _row(cp.cards['t_new'], rec['stamped_at'])
    assert 'escalation_deadline_missing' not in row['violations']
    assert row['escalation']['at'] == rec['deadline_at']
    assert [m for m, _, _ in cp.calls].count('PATCH') == 0  # carried in the create request itself
    cp2 = StatefulCP()
    _dispatch(cp2, 'kanban_create', {'title': 'plain', 'assignee': 'default'})
    assert stamp.KEY not in cp2.cards['t_new']['metadata']
    assert [m for m, _, _ in cp2.calls].count('PATCH') == 0
    cp3 = StatefulCP()
    _dispatch(cp3, 'kanban_create', {'title': 'ask', 'assignee': 'default', 'status': 'blocked', 'reason': 'q'})
    assert cp3.cards['t_new']['metadata'][stamp.KEY]['policy'] == 'blocked-admin-review-v1'
    assert 'escalation_deadline_missing' not in _row(cp3.cards['t_new'], NOW)['violations']
    cp4 = StatefulCP()  # a blocked create naming parents is still an admin-review block, not a dependency wait
    _dispatch(cp4, 'kanban_create', {'title': 'ask', 'assignee': 'default', 'status': 'blocked', 'reason': 'q',
                                     'parents': ['t_parent']})
    assert cp4.cards['t_new']['metadata'][stamp.KEY]['policy'] == 'blocked-admin-review-v1'


@pytest.mark.parametrize('status', ['ready'])
def test_create_whose_parents_are_done_lands_runnable_and_needs_no_deadline(status):
    cp = StatefulCP(done=('t_parent',))
    _dispatch(cp, 'kanban_create', {'title': 'c', 'parents': ['t_parent'], 'assignee': 'default', 'status': status})
    card = cp.cards['t_new']
    assert card['status'] == status
    assert stamp.read(card, card['metadata']) is None  # the blocked stamp is not borrowed by the runnable card
    assert 'escalation_deadline_missing' not in project(
        aurora.facts(card, deps=[], deps_unknown=False, now=NOW), now=NOW)['violations']


def test_cli_create_with_parents_carries_the_stamp(monkeypatch):
    import argparse
    monkeypatch.setenv('HERMES_AURORA_KANBAN', '1')
    cp = StatefulCP()
    args = argparse.Namespace(title='child', body='', parent=['t_parent'], assignee='default', json=True)
    assert ak.try_cli_dispatch('create', args, client=cp) == 0
    create = next(b for m, p, b in cp.calls if m == 'POST' and p == '/v1/cards')
    assert create['metadata'][stamp.KEY]['policy'] == 'dependency-wait-v1'
    assert create['metadata'][stamp.KEY]['status'] == 'blocked'
    card = cp.cards['t_new']
    assert stamp.read(card, card['metadata']) == create['metadata'][stamp.KEY]['deadline_at']
    cp2 = StatefulCP()
    args = argparse.Namespace(title='plain', body='', assignee='default', json=True)
    assert ak.try_cli_dispatch('create', args, client=cp2) == 0
    assert stamp.KEY not in (next(b for m, p, b in cp2.calls if p == '/v1/cards').get('metadata') or {})


@pytest.mark.parametrize('via_cli', [False, True])
def test_link_that_blocks_a_ready_card_stamps_its_dependency_wait(via_cli, monkeypatch):
    import argparse
    cp = StatefulCP(status='ready')
    now = int(datetime.now(UTC).timestamp())
    if via_cli:
        monkeypatch.setenv('HERMES_AURORA_KANBAN', '1')
        assert ak.try_cli_dispatch('link', argparse.Namespace(parent_id='t_parent', child_id='t_park', json=True),
                                   client=cp) == 0
    else:
        _dispatch(cp, 'kanban_link', {'parent_id': 't_parent', 'child_id': 't_park'})
    card = cp.cards['t_park']
    rec = card['metadata'][stamp.KEY]
    assert card['status'] == 'blocked' and rec['policy'] == 'dependency-wait-v1' and rec['source_kind'] == 'linked'
    assert now + 86400 <= rec['deadline_at'] <= now + 86405
    assert 'escalation_deadline_missing' not in _row(card, now)['violations']


def test_link_never_renews_or_invents_a_deadline():
    cp = StatefulCP(status='running')  # a running card is not moved by a link
    _dispatch(cp, 'kanban_link', {'parent_id': 't_parent', 'child_id': 't_park'})
    assert stamp.KEY not in cp.cards['t_park']['metadata']
    cp = StatefulCP(status='ready', done=('t_parent',))  # a done prerequisite does not block
    _dispatch(cp, 'kanban_link', {'parent_id': 't_parent', 'child_id': 't_park'})
    assert stamp.KEY not in cp.cards['t_park']['metadata']
    old = stamp.iso(int(datetime.now(UTC).timestamp()) - 3 * 86400)
    cp = StatefulCP(status='blocked')  # an older block episode keeps its own (here missing) deadline
    cp.cards['t_park'].update(block_kind='dependency', blocked_at=old)
    _dispatch(cp, 'kanban_link', {'parent_id': 't_parent', 'child_id': 't_park'})
    assert stamp.KEY not in cp.cards['t_park']['metadata']
    cp = StatefulCP(status='blocked')  # a human block is not a dependency wait
    cp.cards['t_park'].update(block_kind='human', blocked_at=stamp.iso(int(datetime.now(UTC).timestamp())))
    _dispatch(cp, 'kanban_link', {'parent_id': 't_parent', 'child_id': 't_park'})
    assert stamp.KEY not in cp.cards['t_park']['metadata']
    cp = StatefulCP(status='ready')  # an already stamped current episode is not renewed
    _dispatch(cp, 'kanban_link', {'parent_id': 't_parent', 'child_id': 't_park'})
    first = dict(cp.cards['t_park']['metadata'][stamp.KEY])
    _dispatch(cp, 'kanban_link', {'parent_id': 't_other', 'child_id': 't_park'})
    assert cp.cards['t_park']['metadata'][stamp.KEY] == first
    assert [m for m, _, _ in cp.calls].count('PATCH') == 1


def test_stamp_link_ignores_replies_without_a_blocked_dependency_card():
    from hermes_cli import aurora_kanban_dispatch as dispatch
    cp = StatefulCP()
    fresh = stamp.iso(int(datetime.now(UTC).timestamp()))
    for res in (None, {}, 'x', {'card': None}, {'card': 'x'},
                {'card': {'status': 'ready', 'block_kind': 'dependency', 'blocked_at': fresh}},
                {'card': {'status': 'blocked', 'block_kind': 'dependency', 'blocked_at': None}}):
        dispatch._stamp_link(cp, 't_park', res, actor='a')
    for res in (None, {}, 'x', {'card': None}, {'card': 'x'}, {'card': {'status': None}}):
        dispatch._stamp_landed(cp, 't_park', res, kind='blocked', actor='a')
    assert cp.calls == []
    # A dependency block whose reply carries no metadata mapping is still stamped once.
    dispatch._stamp_link(cp, 't_park', {'card': {'status': 'blocked', 'block_kind': 'dependency',
                                                 'blocked_at': fresh, 'metadata': None, 'version': 1}}, actor='a')
    assert cp.cards['t_park']['metadata'][stamp.KEY]['policy'] == 'dependency-wait-v1'


def test_create_stamp_only_for_runnable_creates_with_parents():
    from hermes_cli import aurora_kanban_dispatch as dispatch
    assert dispatch._create_stamp('triage', ['t_p']) == {}  # the control plane keeps triage as triage
    assert dispatch._create_stamp('ready', []) == {}
    assert dispatch._create_stamp('todo', ['t_p'])[stamp.KEY]['policy'] == 'dependency-wait-v1'


def test_failed_stamp_never_fails_the_landed_block():
    cp = StatefulCP(fail_metadata=True)
    out = _dispatch(cp, 'kanban_block', {'task_id': 't_park', 'reason': 'x'})
    assert out['ok'] is True and cp.cards['t_park']['status'] == 'blocked'
    row = _row(cp.cards['t_park'], int(datetime.now(UTC).timestamp()))
    assert 'escalation_deadline_missing' in row['violations']  # missing stays missing; nothing invented


NOW = 1_796_100_000


def _rec(status, *, deadline=NOW + 86400, stamped=NOW, wake=None, version=1):
    return {'version': version, 'status': status, 'stamped_at': stamped, 'deadline_at': deadline, 'wake_at': wake}


@pytest.mark.parametrize('card, expected', [
    ({'status': 'blocked', 'blocked_at': NOW}, NOW + 86400),
    ({'status': 'blocked'}, NOW + 86400),
    ({'status': 'todo', 'blocked_at': NOW + 3600}, NOW + 86400),  # only a blocked park is bound to blocked_at
])
def test_read_accepts_the_current_park(card, expected):
    assert stamp.read(card, {stamp.KEY: _rec(card['status'])}) == expected


@pytest.mark.parametrize('card, meta', [
    ({'status': 'ready'}, {stamp.KEY: _rec('blocked')}),  # stamped for another status
    ({'status': 'blocked', 'blocked_at': NOW + 3600}, {stamp.KEY: _rec('blocked')}),  # a later re-block
    ({'status': 'scheduled'}, {stamp.KEY: _rec('scheduled', wake=NOW), 'scheduled_until': stamp.iso(NOW + 60)}),
    ({'status': 'scheduled'}, {stamp.KEY: _rec('scheduled', wake=NOW)}),  # wake gone
    ({'status': 'blocked'}, {stamp.KEY: _rec('blocked', version=2)}),
    ({'status': 'blocked'}, {stamp.KEY: _rec('blocked', deadline=True)}),
    ({'status': 'blocked'}, {stamp.KEY: _rec('blocked', deadline='1796186400')}),
    ({'status': 'blocked'}, {stamp.KEY: _rec('blocked', deadline=0)}),
    ({'status': 'blocked'}, {stamp.KEY: _rec('blocked', stamped=None)}),
    ({'status': 'blocked'}, {stamp.KEY: _rec('blocked', stamped=True)}),
    ({'status': 'blocked'}, {stamp.KEY: _rec('blocked', stamped=0)}),
    ({'status': 'blocked'}, {stamp.KEY: _rec('blocked', deadline=-1)}),
    ({'status': 'blocked'}, {stamp.KEY: 'x'}),
    ({'status': 'blocked'}, {}),
])
def test_read_rejects_foreign_or_malformed_stamps(card, meta):
    assert stamp.read(card, meta) is None


def test_read_scheduled_bound_to_its_clock():
    meta = {stamp.KEY: _rec('scheduled', wake=NOW, deadline=NOW + 600), 'scheduled_until': stamp.iso(NOW)}
    assert stamp.read({'status': 'scheduled'}, meta) == NOW + 600


def test_blocked_reblock_within_slack_is_same_episode():
    meta = {stamp.KEY: _rec('blocked')}
    assert stamp.read({'status': 'blocked', 'blocked_at': stamp.iso(NOW + stamp.BLOCK_SLACK_S)}, meta) == NOW + 86400
    assert stamp.read({'status': 'blocked', 'blocked_at': stamp.iso(NOW + stamp.BLOCK_SLACK_S + 1)}, meta) is None


@pytest.mark.parametrize('status, kw, expected', [
    ('ready', {}, None), ('running', {}, None), ('todo', {}, None), ('scheduled', {}, None),
    ('scheduled', {'wake_at': NOW + 10}, NOW + 610), ('blocked', {}, NOW + 86400),
    ('todo', {'parents': True}, None), ('ready', {'parents': True}, None),
    ('blocked', {'parents': True}, NOW + 86400),
])
def test_policy(status, kw, expected):
    rec = stamp.policy(status, kind='k', now=NOW, **kw)
    assert (rec and rec['deadline_at']) == expected


def test_policy_names_dependency_waits_apart_from_admin_review():
    assert stamp.policy('blocked', kind='k', now=NOW, parents=True)['policy'] == 'dependency-wait-v1'
    assert stamp.policy('blocked', kind='k', now=NOW)['policy'] == 'blocked-admin-review-v1'


@pytest.mark.parametrize('value, expected', [
    (True, None), (0, None), (-5, None), (12.7, 12), ('', None), ('nope', None), (None, None),
    ('2026-12-01T00:00:00Z', 1796083200), ('2026-12-01T00:00:00', 1796083200),
    ('2026-12-01T02:00:00+02:00', 1796083200),  # an explicit offset is kept, not overwritten with UTC
    ('1970-01-01T00:00:00Z', None), ('1969-12-31T00:00:00Z', None),  # no positive clock
])
def test_epoch(value, expected):
    assert stamp.epoch(value) == expected


def test_epoch_reads_naive_text_as_utc_in_any_local_zone(monkeypatch):
    import time
    monkeypatch.setenv('TZ', 'America/New_York')
    time.tzset()
    try:
        assert stamp.epoch('2026-12-01T00:00:00') == 1796083200
    finally:
        monkeypatch.undo()
        time.tzset()


def test_wake_backstop_keeps_valid_clock_only():
    assert stamp.wake_backstop('2026-12-01T00:00:00Z', now=NOW) == '2026-12-01T00:00:00Z'
    assert stamp.wake_backstop('garbage', now=NOW) == stamp.iso(NOW + 86400)


TIMED_Q = 'Waiting on the merge train SCHEDULED_UNTIL=2026-12-02T03:00:00Z'
TIMED_WAKE = _epoch('2026-12-02T03:00:00+00:00')


def _assert_timed_park(card: dict, kind: str) -> None:
    assert card['status'] == 'scheduled' and card['metadata']['scheduled_until'] == '2026-12-02T03:00:00Z'
    rec = card['metadata'][stamp.KEY]
    assert rec['policy'] == 'scheduled-wake-grace-v1' and rec['status'] == 'scheduled' and rec['source_kind'] == kind
    assert rec['wake_at'] == TIMED_WAKE and rec['deadline_at'] == TIMED_WAKE + stamp.SCHEDULE_GRACE_S
    facts = aurora.facts(card, deps=[], deps_unknown=False, now=TIMED_WAKE - 3600)
    assert facts['deadline_at'] == TIMED_WAKE + stamp.SCHEDULE_GRACE_S
    row = project(facts, now=TIMED_WAKE - 3600)
    assert not {'escalation_deadline_missing', 'scheduled_wake_missing'} & set(row['violations'])
    assert row['escalation']['at'] == TIMED_WAKE + stamp.SCHEDULE_GRACE_S


@pytest.mark.parametrize('lease', [True, False])
def test_time_phrase_block_the_cp_parks_is_stamped_from_its_landed_wake(lease):
    """t_a964a1c87eb0422b: the CP turns a SCHEDULED_UNTIL block into a scheduled park; stamp that park's clock."""
    cp = StatefulCP()
    env = ENV if lease else {k: v for k, v in ENV.items() if 'LEASE' not in k and 'RUN_ID' not in k}
    _dispatch(cp, 'kanban_block', {'task_id': 't_park', 'reason': TIMED_Q}, env=env)
    assert any('/leases/' in p for _, p, _ in cp.calls) is lease
    _assert_timed_park(cp.cards['t_park'], 'blocked')


def test_cli_time_phrase_block_is_stamped_from_its_landed_wake(monkeypatch):
    import argparse
    monkeypatch.setenv('HERMES_AURORA_KANBAN', '1')
    cp = StatefulCP()
    assert ak.try_cli_dispatch('block', argparse.Namespace(task_id='t_park', reason=[TIMED_Q], json=True),
                               client=cp) == 0
    _assert_timed_park(cp.cards['t_park'], 'blocked')


def test_time_phrase_blocked_create_is_stamped_from_its_landed_wake():
    cp = StatefulCP()
    _dispatch(cp, 'kanban_create', {'title': 'wait', 'assignee': 'default', 'status': 'blocked', 'reason': TIMED_Q})
    _assert_timed_park(cp.cards['t_new'], 'created')
    patches = [(p, b) for m, p, b in cp.calls if m == 'PATCH']
    assert len(patches) == 1 and patches[0][0] == '/v1/cards/t_new'  # one restamp of the landed park


def test_landed_wake_reads_metadata_then_top_level_clock():
    from hermes_cli.aurora_kanban_dispatch import _landed_wake_at
    assert _landed_wake_at({'metadata': {'scheduled_until': '2026-12-02T03:00:00Z'},
                            'scheduled_until': '2026-12-03T03:00:00Z'}) == TIMED_WAKE
    assert _landed_wake_at({'metadata': {}, 'scheduled_until': '2026-12-02T03:00:00Z'}) == TIMED_WAKE
    assert _landed_wake_at({'metadata': 'x', 'scheduled_until': '2026-12-02T03:00:00Z'}) == TIMED_WAKE
    assert _landed_wake_at({'metadata': {'scheduled_until': 'soon'}}) is None


def test_scheduled_landing_without_a_clock_still_writes_no_deadline():
    """No clock on the landed park: nothing is invented (the census keeps reporting it as missing)."""
    from hermes_cli.aurora_kanban_dispatch import _stamp_landed
    cp = StatefulCP()
    _stamp_landed(cp, 't_park', {'card': {'status': 'scheduled', 'metadata': {}}}, kind='blocked', actor='a')
    assert cp.calls == []


def test_stamp_created_leaves_other_landings_and_current_stamps_alone():
    from hermes_cli.aurora_kanban_dispatch import _stamp_created
    cp = StatefulCP()
    timed = {'id': 't_park', 'version': 1, 'status': 'scheduled',
             'metadata': {'scheduled_until': '2026-12-02T03:00:00Z'}}
    for res in (None, ['card'], {'card': 'x'}, {'card': {**timed, 'status': 'blocked', 'blocked_at': stamp.iso(NOW)}},
                {'card': {**timed, 'id': ''}}):
        _stamp_created(cp, res, actor='a')
    assert cp.calls == []
    current = stamp.policy('scheduled', kind='created', now=NOW, wake_at=TIMED_WAKE)
    _stamp_created(cp, {'card': {**timed, 'metadata': {**timed['metadata'], stamp.KEY: current}}}, actor='a')
    assert cp.calls == []  # its own park's stamp is never renewed
    _stamp_created(cp, {'card': timed}, actor='a')
    assert cp.cards['t_park']['metadata'][stamp.KEY]['wake_at'] == TIMED_WAKE
    cp2 = StatefulCP()  # a landed card whose metadata is not a mapping still gets its top-level clock stamped
    _stamp_created(cp2, {'card': {'id': 't_park', 'version': 1, 'status': 'scheduled', 'metadata': 'x',
                                  'scheduled_until': '2026-12-02T03:00:00Z'}}, actor='a')
    assert cp2.cards['t_park']['metadata'][stamp.KEY]['wake_at'] == TIMED_WAKE


def test_blocked_landing_never_borrows_a_stale_schedule_clock():
    """Only a scheduled landing reads the landed wake; a block over a leftover scheduled_until records none."""
    from hermes_cli.aurora_kanban_dispatch import _stamp_landed
    cp = StatefulCP()
    _stamp_landed(cp, 't_park', {'card': {'version': 1, 'status': 'blocked', 'blocked_at': stamp.iso(NOW),
                                       'metadata': {'scheduled_until': '2026-12-02T03:00:00Z'}}},
                  kind='blocked', actor='a')
    rec = cp.cards['t_park']['metadata'][stamp.KEY]
    assert rec['policy'] == 'blocked-admin-review-v1' and rec['wake_at'] is None
    assert rec['stamped_at'] == NOW


@pytest.mark.parametrize('mode', ['lease', 'patch', 'create'])
def test_time_phrase_conversion_cas_preserves_newer_park(mode):
    class ReparkCP(StatefulCP):
        def _request(self, method, path, *, query=None, body=None):
            result = super()._request(method, path, query=query, body=body)
            transition = ((method == 'POST' and (path.endswith('/block') or path == '/v1/cards')) or
                          (method == 'PATCH' and body.get('status') == 'blocked'))
            if transition:
                card = self.cards[result['card']['id']]
                card['version'] += 1
                card['metadata'].update(scheduled_until=stamp.iso(TIMED_WAKE + 7200),
                                       actionability_deadline=stamp.policy('scheduled', kind='newer', now=NOW,
                                                                           wake_at=TIMED_WAKE + 7200))
            return result

    cp = ReparkCP()
    env = ENV if mode == 'lease' else {k: v for k, v in ENV.items() if 'LEASE' not in k and 'RUN_ID' not in k}
    args = ({'title': 'wait', 'status': 'blocked', 'reason': TIMED_Q} if mode == 'create' else
            {'task_id': 't_park', 'reason': TIMED_Q})
    out = _dispatch(cp, 'kanban_create' if mode == 'create' else 'kanban_block', args, env=env)
    assert out['ok'] is True
    card = cp.cards['t_new' if mode == 'create' else 't_park']
    meta = card['metadata']
    assert meta['scheduled_until'] == stamp.iso(TIMED_WAKE + 7200)
    assert meta[stamp.KEY]['source_kind'] == 'newer'
    assert stamp.read(card, meta) == TIMED_WAKE + 7200 + stamp.SCHEDULE_GRACE_S
    patches = [body for method, _, body in cp.calls if method == 'PATCH' and stamp.KEY in body.get('metadata', {})]
    assert len(patches) == 1 and patches[0]['expected_version'] == card['version'] - 1


def test_top_level_landed_wake_is_readable_by_census():
    from hermes_cli.aurora_kanban_dispatch import _stamp_landed
    cp = StatefulCP(status='scheduled')
    cp.cards['t_park']['scheduled_until'] = '2026-12-02T03:00:00Z'
    _stamp_landed(cp, 't_park', {'card': deepcopy(cp.cards['t_park'])}, kind='blocked', actor='a')
    _assert_timed_park(cp.cards['t_park'], 'blocked')
