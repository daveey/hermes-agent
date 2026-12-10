"""HTTP validators must never bypass authority reads."""
from types import SimpleNamespace

from fastapi import FastAPI
from fastapi.testclient import TestClient
import pytest

from hermes_cli.web_routers.browse_response import conditional_browse
from hermes_cli.web_routers import sessions


def test_conditional_response_is_private_and_tracks_payload():
    request = SimpleNamespace(headers={})
    first = conditional_browse({'profile': 'a', 'title': 'old'}, request)
    assert first.status_code == 200
    etag = first.headers['etag']
    assert first.headers['cache-control'] == 'private, no-cache'
    assert 'Cookie' in first.headers['vary']
    for value in (etag, 'W/' + etag, '"other", ' + etag, '*'):
        request.headers['if-none-match'] = value
        result = conditional_browse({'profile': 'a', 'title': 'old'}, request)
        assert result.status_code == 304 and result.body == b''
    request.headers['if-none-match'] = etag
    assert conditional_browse({'profile': 'b', 'title': 'old'}, request).status_code == 200
    assert conditional_browse({'profile': 'a', 'title': 'new'}, request).status_code == 200


@pytest.mark.parametrize('path', ['/api/sessions/sid', '/api/sessions/sid/timeline'])
def test_mounted_routes_revalidate_before_304(monkeypatch, path):
    app = FastAPI()
    app.include_router(sessions.manage_router)
    reads = []
    deleted = [False]

    def read(fn, profile, callback, **kwargs):
        from fastapi import HTTPException
        reads.append(profile)
        if deleted[0]:
            raise HTTPException(status_code=404, detail='gone')
        return {'profile': profile, 'id': 'sid'}

    monkeypatch.setattr(sessions, '_browse_read', read)
    monkeypatch.setattr(sessions, '_serving_profile', lambda profile: profile or 'default')
    with TestClient(app) as client:
        first = client.get(path, params={'profile': 'a'})
        assert first.status_code == 200
        etag = first.headers['etag']
        assert client.get(path, params={'profile': 'a'}, headers={'If-None-Match': etag}).status_code == 304
        assert reads == ['a', 'a']
        assert client.get(path, params={'profile': 'b'}, headers={'If-None-Match': etag}).status_code == 200
        deleted[0] = True
        assert client.get(path, params={'profile': 'a'}, headers={'If-None-Match': etag}).status_code == 404
