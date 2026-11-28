"""The optional composed release suite must never enroll an ambient localhost peer."""
import urllib.error

import pytest

from tests.hermes_cli import test_owner_release_composed as composed


@pytest.mark.parametrize('required', [False, True])
def test_unconfigured_composed_suite_never_probes_ambient_service(monkeypatch, required):
    monkeypatch.delenv('HERMES_COMPOSED_BOARD_URL', raising=False)
    monkeypatch.setenv('HERMES_COMPOSED_REQUIRED', '1' if required else '0')
    # The generic accounting Board source is not an owner-release service opt-in.
    monkeypatch.setenv('HERMES_TEST_BOARD_SOURCE', '/generic-accounting-source')
    calls = []
    monkeypatch.setattr(composed, '_raw', lambda *args: calls.append(args) or {})
    expected = pytest.fail.Exception if required else pytest.skip.Exception
    with pytest.raises(expected, match='explicit HERMES_COMPOSED_BOARD_URL'):
        composed.server.__wrapped__()
    assert calls == []


def test_explicit_service_still_requires_authenticated_enrollment(monkeypatch):
    url = 'http://127.0.0.1:28794'
    monkeypatch.setenv('HERMES_COMPOSED_BOARD_URL', url)
    monkeypatch.setattr(composed, 'URL', url)
    calls = []
    monkeypatch.setattr(composed, '_raw', lambda *args: calls.append(args) or {})
    assert composed.server.__wrapped__() == url
    assert len(calls) == 1
    path, key, payload = calls[0]
    assert path == '/v1/admin/gateways' and key == composed.ADMIN
    assert payload['name'].startswith('ct-probe-')


def test_explicit_service_auth_failure_is_not_silently_skipped(monkeypatch):
    url = 'http://127.0.0.1:28794'
    monkeypatch.setenv('HERMES_COMPOSED_BOARD_URL', url)
    monkeypatch.delenv('HERMES_COMPOSED_REQUIRED', raising=False)
    monkeypatch.setattr(composed, 'URL', url)
    def refused(*args):
        raise urllib.error.HTTPError(url, 401, 'unauthorized', {}, None)
    monkeypatch.setattr(composed, '_raw', refused)
    with pytest.raises(urllib.error.HTTPError) as captured:
        composed.server.__wrapped__()
    assert captured.value.code == 401
