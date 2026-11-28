"""Strict provider inputs and home/lifetime custody. [daveey]"""
import pytest

from hermes_session_state_collect import collect
from hermes_session_state_requests import collect_requests, register_request_provider


@pytest.mark.parametrize('value', [
    None, {}, False, 0, '', 'bad', [None], ['bad'], [{'requestId': 'id'}],
    [{'requestId': 5, 'owner': {}}], [{'requestId': '', 'owner': {}}], [{'requestId': 'id', 'owner': 'x'}],
])
def test_malformed_request_source_is_unknown(db, tmp_path, monkeypatch, value):
    monkeypatch.setenv('HERMES_HOME', str(tmp_path))
    dispose = register_request_provider('test', lambda context: value)
    try:
        inputs = collect(db, 'chat')
        assert inputs['requests'] == []
        # The diagnostic names the broken provider contract, not an incidental crash.
        assert inputs['errors']['requests:test'].startswith('ValueError: request provider must return')
    finally:
        dispose()


def test_canonical_request_list_is_accepted(tmp_path, monkeypatch):
    monkeypatch.setenv('HERMES_HOME', str(tmp_path))
    value = [{'requestId': 'id', 'owner': {}}]
    dispose = register_request_provider('test', lambda context: value)
    try:
        assert collect_requests(tmp_path, 'chat', ['chat'], {}) == (value, {})
    finally:
        dispose()


def test_disposed_provider_is_no_longer_read(tmp_path, monkeypatch):
    monkeypatch.setenv('HERMES_HOME', str(tmp_path))
    observed = []
    dispose = register_request_provider('test', lambda context: observed.append(1) or [])
    dispose()
    assert collect_requests(tmp_path, 'chat', ['chat'], {}) == ([], {})
    assert observed == []


def test_known_empty_source_and_replacement_custody(tmp_path, monkeypatch):
    monkeypatch.setenv('HERMES_HOME', str(tmp_path))
    old = register_request_provider('test', lambda context: None)
    new = register_request_provider('test', lambda context: [])
    old()
    assert collect_requests(tmp_path, 'chat', ['chat'], {}) == ([], {})
    # Re-registering the same callable still creates a new lifetime.
    observed = []

    def reader(context):
        observed.append(context['tip'])
        return []

    first = register_request_provider('test', reader)
    replacement = register_request_provider('test', reader)
    first()
    try:
        assert collect_requests(tmp_path, 'chat', ['chat'], {}) == ([], {})
        assert observed == ['chat']
        assert collect_requests(tmp_path / 'foreign', 'chat', ['chat'], {}) == ([], {})
    finally:
        new()
        replacement()


def test_provider_capture_is_detached_and_scoped(tmp_path, monkeypatch):
    monkeypatch.setenv('HERMES_HOME', str(tmp_path))
    original = [{'requestId': 'one', 'owner': {'gatewayId': 'install:abc'}, 'state': 'withdrawn'}]
    seen = []

    def reader(context):
        seen.append(context)
        return original

    dispose = register_request_provider('test', reader)
    try:
        assert collect_requests(tmp_path / 'foreign', 'chat', ['chat'], {}) == ([], {})
        assert seen == []
        values, errors = collect_requests(tmp_path, 'chat', ['root', 'chat'], {'profile': 'default'})
        assert not errors and values == original
        assert seen[0]['lineage'] == ['root', 'chat']
        values[0]['owner']['gatewayId'] = 'changed'
        assert original[0]['owner']['gatewayId'] == 'install:abc'
    finally:
        dispose()
