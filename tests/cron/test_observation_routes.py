"""Observation rollout is read-only and falls back only on an absent route."""

from persistence.core.errors import StoreUnavailable, PermanentStoreError
import io
import json
import sqlite3
import urllib.error
from types import SimpleNamespace

import pytest

from cron.storage.config import PrimaryConfig
from cron.storage.connection import Connection
from hermes_cli.control_plane import ControlPlaneError
from tui_gateway import project_changes


@pytest.mark.parametrize('status', [404, 401, 403, 503])
def test_cron_observe_fallback_only_for_old_cp(monkeypatch, status):
    calls = []

    class Opener:
        def open(self, request, timeout):
            calls.append(request)
            if request.full_url.endswith(('/pending-delivery-keys', '/observe')):
                raise urllib.error.HTTPError(request.full_url, status, 'fixture', {}, io.BytesIO(b'{}'))
            return io.BytesIO(json.dumps({'results': [{'columns': ['execution_id'], 'rows': [['p']], 'rowcount': 1}]}).encode())

    monkeypatch.setattr('urllib.request.build_opener', lambda *args: Opener())
    connection = Connection(PrimaryConfig('http://127.0.0.1:1', 'fixture', 'scope-a'))
    if status == 404:
        assert connection.pending_delivery_keys() == ('p',)
        assert len(calls) == 3
        assert json.loads(calls[2].data)['read_only'] is True
    else:
        with pytest.raises(StoreUnavailable):
            connection.pending_delivery_keys()
        assert len(calls) == 1
    assert calls[0].headers['X-hermes-store-scope'] == 'scope-a'
    assert not connection.in_transaction


def test_cron_typed_missing_uses_existing_observation(monkeypatch):
    calls = []

    class Opener:
        def open(self, request, timeout):
            calls.append(request)
            if request.get_method() == 'GET':
                raise urllib.error.HTTPError(request.full_url, 404, 'fixture', {}, io.BytesIO(b'{}'))
            return io.BytesIO(json.dumps({'results': [{'columns': ['execution_id'], 'rows': [['p']], 'rowcount': 1}]}).encode())

    monkeypatch.setattr('urllib.request.build_opener', lambda *args: Opener())
    connection = Connection(PrimaryConfig('http://127.0.0.1:1', 'fixture', 'scope-a'))
    assert connection.pending_delivery_keys() == ('p',)
    assert [call.get_method() for call in calls] == ['GET', 'POST']
    assert calls[-1].full_url.endswith('/observe')
    assert not connection.in_transaction


@pytest.mark.parametrize('status', [404, 401, 403, 503])
def test_projects_observe_fallback_only_for_old_cp(monkeypatch, tmp_path, status):
    calls = []
    monkeypatch.setattr(project_changes, 'open_primary', lambda path: SimpleNamespace(url='http://fixture', token='credential', profile='coder'))

    def request(self, method, path, **kwargs):
        calls.append((path, kwargs['body']))
        if path.endswith('/observe'):
            raise ControlPlaneError('fixture', status=status)
        return {'results': [{'rows': [[7]]}]}

    monkeypatch.setattr(project_changes.ControlPlaneClient, 'request', request)
    if status == 404:
        assert project_changes.project_revision(tmp_path) == ('aurora', 'http://fixture', 'coder', 7)
        assert len(calls) == 2
        assert calls[1][1]['read_only'] is True
    else:
        with pytest.raises(ControlPlaneError):
            project_changes.project_revision(tmp_path)
        assert len(calls) == 1
    assert calls[0][1] == {'profile': 'coder'}
