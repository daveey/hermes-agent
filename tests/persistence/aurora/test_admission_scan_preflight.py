"""Webhook reads and idle media sweeps must not download the runtime ledger."""
from __future__ import annotations

import os
from types import SimpleNamespace

import pytest

from gateway import session_ingress_media as media
from tests.persistence.aurora.test_unfinalized_webhook_admissions import _FakeWire, _repo


def test_empty_webhook_payloads_skip_runtime_ledger(tmp_path):
    wire = _FakeWire()
    assert _repo(tmp_path, wire).webhook_ingress_payloads(chat_id='chat') == []
    assert [path for _, path, _ in wire.calls] == ['/v1/sessions']
    assert wire.calls[0][2]['query']['sources'] == 'webhook'


def test_webhook_payloads_include_ended_sessions_and_all_statuses(tmp_path):
    def payload(chat='chat', **native):
        return {'native_text_v1': {'source': {'platform': 'webhook', 'chat_id': chat}, **native}}

    wanted = [payload(), payload()]
    rows = []
    for seq, (status, body) in enumerate([
        ('terminal', wanted[0]), ('queued', wanted[1]),
        ('terminal', payload('other')), ('terminal', payload(automation={'kind': 'watch'})),
        ('terminal', {'native_text_v1': {'source': {'platform': 'telegram', 'chat_id': 'chat'}}}),
        ('terminal', {'native_text_v1': {'source': None}}),
    ], 1):
        rows.append({'seq': seq, 'admission_id': f'a{seq}', 'request_id': f'r{seq}',
                     'principal_id': 'p', 'session_id': 'ended', 'payload': body,
                     'intent': 'queue', 'status': status, 'owner_epoch': 1, 'generation': 1})
    wire = _FakeWire(sessions=[{'id': 'ended', 'source': 'webhook', 'ended_at': '2026-12-01T00:00:00Z'}],
                     admissions_by_session={'ended': rows})
    assert _repo(tmp_path, wire).webhook_ingress_payloads(chat_id='chat') == wanted
    assert [path for _, path, _ in wire.calls] == ['/v1/sessions', '/v1/sessions/ended/admissions']
    assert wire.calls[1][2]['query']['pending_only'] == 'false'


@pytest.mark.parametrize('state', ['missing', 'empty', 'fresh', 'directory'])
def test_idle_aurora_media_sweep_skips_runtime_ledger(tmp_path, monkeypatch, state):
    root = tmp_path / 'media'
    if state != 'missing':
        root.mkdir()
    if state in {'fresh', 'directory'}:
        digest = root / ('a' * 64)
        digest.mkdir()
        path = digest / 'document.pdf'
        if state == 'fresh':
            path.write_bytes(b'fresh')
            os.utime(path, (200000, 200000))
        else:
            path.mkdir()
            os.utime(path, (1, 1))
    monkeypatch.setattr(media, '_media_root', lambda: root)
    monkeypatch.setattr(media, '_last_sweep', {})
    wire = _FakeWire()
    repo = _repo(tmp_path, wire)
    store = SimpleNamespace(scope=repo._ctx.scope, admissions=repo)
    assert media.sweep_settled_media(store, now=200000) == 0
    assert wire.calls == []


def test_old_local_media_still_checks_ownership_and_throttles(tmp_path, monkeypatch):
    root = tmp_path / 'media'
    digest = root / ('a' * 64)
    digest.mkdir(parents=True)
    path = digest / 'document.pdf'
    path.write_bytes(b'old')
    os.utime(path, (1, 1))
    reference = {'path': str(path), 'sha256': digest.name}
    calls = []
    admissions = SimpleNamespace(settled_media=lambda: calls.append('settled') or [[reference]])
    store = SimpleNamespace(scope=SimpleNamespace(hermes_home_key=str(tmp_path)), admissions=admissions)
    monkeypatch.setattr(media, '_media_root', lambda: root)
    monkeypatch.setattr(media, '_last_sweep', {})
    monkeypatch.setattr(media, 'release_unheld_media',
                        lambda store, refs, **kw: calls.append((refs, kw)) or 1)
    assert media.sweep_settled_media(store, now=200000) == 1
    assert calls == ['settled', ([reference], {'retain_history': False})]
    assert media.sweep_settled_media(store, now=200001) == 0
    assert len(calls) == 2
