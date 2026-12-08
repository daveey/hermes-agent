"""Typed observation watermarks must be epochs at the shared listing boundary."""
import pytest

from persistence.aurora._sessions import AuroraSessions
from persistence.conversation.sessions import SessionQuery, SessionWindow
from persistence.core.errors import PersistenceError
from persistence.core.identity import SessionId
from tests.persistence.aurora import test_typed_listing as typed

cp = typed.cp
loopback_only = typed.loopback_only


def install_watermark(cp, watermark):
    typed.install(cp)
    respond = cp.respond

    def with_watermark(path, body):
        value = respond(path, body)
        if path.endswith(typed.BASE + 'read'):
            value['session']['last_read_at'] = watermark
        return value

    cp.respond = with_watermark


@pytest.mark.parametrize('compact', [False, True])
@pytest.mark.parametrize('consumer', ['list', 'summary'])
@pytest.mark.parametrize('watermark,epoch,unread', [
    (None, None, False),
    (0, 0, True),
    (1700000000.0, 1700000000.0, False),
    ('1970-01-01T00:00:00+00:00', 0.0, True),
    ('2023-11-14T22:13:19Z', 1699999999.0, True),
    ('2023-11-14T22:13:20+00:00', 1700000000.0, False),
    ('2023-11-14T23:13:21+01:00', 1700000001.0, False),
])
def test_public_typed_watermark(cp, watermark, epoch, unread, consumer, compact):
    install_watermark(cp, watermark)
    repo = AuroraSessions(cp.ctx)
    if consumer == 'list':
        entries = repo.list_sessions(SessionQuery(session_key='selected', include_children=True),
            SessionWindow(limit=1), compact_rows=compact)
        assert len(entries) == 1
        entry = entries[0]
    else:
        entry = repo.summary(SessionId('t-000'), compact_rows=compact)
    assert entry is not None
    assert entry.session.session_id == 't-000'
    assert entry.session.last_read_at == epoch
    assert entry.unread is unread
    assert entry.preview == 'preview'
    selected = [(p, b) for p, b in cp.requests if p != typed.listing_wire.METADATA_PATH]
    assert len(selected) == 4
    assert all(body['session_id'] == 't-000' for _, body in selected)
    assert all('/receipts/' not in path and '/catalog/' not in path for path, _ in selected)
    assert not cp.ctx.scope.profile_dir.exists()


@pytest.mark.parametrize('watermark', ['not-a-timestamp', '2023-11-14T22:13:20', True, {}, []])
def test_malformed_typed_watermark_refuses(cp, watermark):
    install_watermark(cp, watermark)
    with pytest.raises(PersistenceError):
        AuroraSessions(cp.ctx).summary(SessionId('t-000'))
    assert len(cp.requests) == 2
