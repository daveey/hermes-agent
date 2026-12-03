"""Transcript ingress on SQLite: inline base64 images never reach ``messages.content`` (``@image:`` references
stay), and a ``user`` append keyed by ``display_metadata.submission_id`` is idempotent."""

from __future__ import annotations

import sqlite3
from contextlib import closing

from persistence.conversation.messages import NewMessage
from persistence.conversation.sessions import NewSession
from persistence.core.identity import SessionId
from persistence.sqlite.conversation._store.content_ingress import sanitize_content_for_sql

from tests.persistence_sqlite.conftest import store_for

S = SessionId("ingress")
BIG_B64 = "iVBORw0KGgo" + "A" * 4096
BIG_URI = f"data:image/png;base64,{BIG_B64}"


def _raw_contents(scope) -> list[str]:
    with closing(sqlite3.connect(store_for(scope))) as conn:
        return [r[0] for r in conn.execute("SELECT content FROM messages WHERE session_id = ? ORDER BY id", (S,))]


def _store(backend, scope):
    store = backend.open(scope)
    store.sessions.create(NewSession(session_id=S, source="desktop"))
    return store


def test_image_ref_turn_stores_the_reference_and_no_base64(backend, scope_a):
    store = _store(backend, scope_a)
    parts = [{"type": "text", "text": "@image:/tmp/snap.png what is this"},
             {"type": "image_url", "image_url": {"url": BIG_URI}}]
    store.messages.append(S, NewMessage(role="user", content=parts, timestamp=1.0))
    (raw,) = _raw_contents(scope_a)
    assert "@image:/tmp/snap.png" in raw
    assert "base64" not in raw and BIG_B64 not in raw


def test_large_inline_image_without_a_reference_becomes_a_marker(backend, scope_a):
    store = _store(backend, scope_a)
    parts = [{"type": "text", "text": "look"}, {"type": "image_url", "image_url": {"url": BIG_URI}}]
    store.messages.append(S, NewMessage(role="user", content=parts, timestamp=1.0))
    store.messages.append(S, NewMessage(role="assistant", content=f"echo {BIG_URI} done", timestamp=2.0))
    user, assistant = _raw_contents(scope_a)
    assert user == "look\n[screenshot]"
    assert assistant == "echo [screenshot] done"


def test_set_user_message_content_never_writes_inline_base64(backend, scope_a):
    store = _store(backend, scope_a)
    row = store.messages.append(S, NewMessage(role="user", content="@image:/tmp/pic.png hi", timestamp=1.0))
    dirty = [{"type": "text", "text": "@image:/tmp/pic.png hi"}, {"type": "image_url", "image_url": {"url": BIG_URI}}]
    assert store.messages.set_user_message_content(S, row, dirty)
    assert _raw_contents(scope_a) == ["@image:/tmp/pic.png hi"]


def test_small_inline_stub_and_url_images_are_kept():
    stub = [{"type": "image_url", "image_url": {"url": "data:image/png;base64,AA=="}}]
    remote = [{"type": "text", "text": "x"}, {"type": "image_url", "image_url": {"url": "https://e.x/a.png"}}]
    assert sanitize_content_for_sql(stub) is stub
    assert sanitize_content_for_sql(remote) is remote
    assert sanitize_content_for_sql("plain") == "plain"
    anthropic = [{"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": BIG_B64}}]
    assert sanitize_content_for_sql(anthropic) == "[screenshot]"


def test_sanitizer_is_idempotent():
    parts = [{"type": "text", "text": "a"}, {"type": "image_url", "image_url": {"url": BIG_URI, "detail": "high"}}]
    once = sanitize_content_for_sql(parts)
    assert once == "a\n[screenshot detail=high]"
    assert sanitize_content_for_sql(once) == once


def test_retried_submission_returns_the_first_row(backend, scope_a):
    store = _store(backend, scope_a)
    meta = {"submission_id": "client-sub-42"}
    first = store.messages.append(S, NewMessage(role="user", content="hello", timestamp=1.0, display_metadata=meta))
    again = store.messages.append(S, NewMessage(role="user", content="hello", timestamp=2.0, display_metadata=meta))
    other = store.messages.append(S, NewMessage(role="user", content="hello", timestamp=3.0,
                                                display_metadata={"submission_id": "client-sub-43"}))
    assert again == first and other != first
    assert _raw_contents(scope_a) == ["hello", "hello"]
    assert store.sessions.get(S).message_count == 2


def test_submission_id_dedup_is_per_session_and_user_only(backend, scope_a):
    store = _store(backend, scope_a)
    other = SessionId("ingress-other")
    store.sessions.create(NewSession(session_id=other, source="desktop"))
    meta = {"submission_id": "same"}
    a = store.messages.append(S, NewMessage(role="user", content="q", timestamp=1.0, display_metadata=meta))
    b = store.messages.append(other, NewMessage(role="user", content="q", timestamp=1.0, display_metadata=meta))
    c1 = store.messages.append(S, NewMessage(role="assistant", content="r", timestamp=2.0, display_metadata=meta))
    c2 = store.messages.append(S, NewMessage(role="assistant", content="r", timestamp=3.0, display_metadata=meta))
    assert len({a, b, c1, c2}) == 4
