"""Regression test: _archive_active_via_mutate forwards typed runtime_fields."""
from __future__ import annotations

from pathlib import Path
from typing import Any

from persistence.aurora._base import Context
from persistence.aurora._messages import AuroraMessages
from persistence.aurora.coordination_cp.transaction import Owner
from persistence.conversation.messages import NewMessage, ReplaceMode
from persistence.core.context import ProfileScope
from persistence.core.identity import SessionId


class _FakeTransport:
    def __init__(self, *, scoped_epoch: int = 42, unscoped_epoch: int = 2757) -> None:
        self.scoped_epoch = scoped_epoch
        self.unscoped_epoch = unscoped_epoch
        self.calls: list[tuple[str, str, dict[str, Any] | None, dict[str, Any] | None]] = []

    def request(
        self,
        method: str,
        path: str,
        *,
        body: dict[str, Any] | None = None,
        query: dict[str, Any] | None = None,
        **_: Any,
    ) -> dict[str, Any]:
        self.calls.append((method, path, body, query))
        if method == "GET" and path == "/v1/runtime/epochs/latest":
            q = query or {}
            if q.get("install_id") and q.get("profile_home"):
                return {"epoch": self.scoped_epoch}
            return {"epoch": self.unscoped_epoch}
        if method == "GET" and path.startswith("/v1/sessions/") and path.endswith("/messages"):
            return {
                "messages": [
                    {
                        "id": 1,
                        "role": "user",
                        "content": "old",
                        "timestamp": 100.0,
                        "active": 1,
                        "compacted": 0,
                    }
                ],
                "has_more": False,
            }
        if method == "GET" and path.startswith("/v1/sessions/"):
            sid = path.rsplit("/", 1)[-1]
            return {
                "session": {
                    "id": sid,
                    "source": "local",
                    "profile_name": "default",
                    "runtime_revision": 7,
                    "runtime_generation": 2,
                    "started_at": 100.0,
                }
            }
        if method == "POST" and path.endswith("/mutate"):
            b = body or {}
            if b.get("install_id") and b.get("profile_home"):
                expected = self.scoped_epoch
            else:
                expected = self.unscoped_epoch
            if b.get("epoch") != expected:
                raise AssertionError(
                    f"stale_epoch: sent epoch={b.get('epoch')!r} with "
                    f"install_id={b.get('install_id')!r}, profile_home={b.get('profile_home')!r}; "
                    f"expected {expected!r}"
                )
            return {"ok": True}
        if method == "POST" and path.endswith("/messages"):
            b = body or {}
            return {
                "message": {
                    "id": 2,
                    "role": b.get("role", "user"),
                    "content": b.get("content", ""),
                    "timestamp": b.get("created_at", 200.0),
                    "message_uid": b.get("message_uid", "uid-2"),
                }
            }
        raise AssertionError(f"unexpected request: {method} {path} body={body} query={query}")


def test_replace_transcript_archive_mutate_forwards_runtime_scope(tmp_path: Path) -> None:
    profile_dir = (tmp_path / "hermes-home").resolve()
    profile_dir.mkdir()
    install_id = "a" * 32
    transport = _FakeTransport(scoped_epoch=42, unscoped_epoch=2757)
    ctx = Context(
        transport=transport,  # type: ignore[arg-type]
        scope=ProfileScope(profile_dir=profile_dir, name="default"),
        read_only=False,
        runtime_scope=Owner(install_id=install_id, profile_home=str(profile_dir)),
    )
    repo = AuroraMessages(ctx)

    result = repo.replace_transcript(
        SessionId("local-test-session"),
        [NewMessage(role="user", content="retry", timestamp=200.0)],
        ReplaceMode.ARCHIVE_DROPPED,
    )

    assert len(result.rows) == 1
    mutate_calls = [c for c in transport.calls if c[0] == "POST" and c[1].endswith("/mutate")]
    assert len(mutate_calls) == 1
    mutate_body = mutate_calls[0][2]
    assert mutate_body is not None
    assert mutate_body["epoch"] == 42
    assert mutate_body["install_id"] == install_id
    assert mutate_body["profile_home"] == str(profile_dir)
    assert mutate_body["operation"] == "compress"


def test_clear_transcript_archive_mutate_forwards_runtime_scope(tmp_path: Path) -> None:
    profile_dir = (tmp_path / "hermes-home").resolve()
    profile_dir.mkdir()
    install_id = "b" * 32
    transport = _FakeTransport(scoped_epoch=43, unscoped_epoch=2757)
    ctx = Context(
        transport=transport,  # type: ignore[arg-type]
        scope=ProfileScope(profile_dir=profile_dir, name="default"),
        read_only=False,
        runtime_scope=Owner(install_id=install_id, profile_home=str(profile_dir)),
    )
    repo = AuroraMessages(ctx)

    repo.clear_transcript(SessionId("local-test-session"))

    mutate_calls = [c for c in transport.calls if c[0] == "POST" and c[1].endswith("/mutate")]
    assert len(mutate_calls) == 1
    mutate_body = mutate_calls[0][2]
    assert mutate_body is not None
    assert mutate_body["epoch"] == 43
    assert mutate_body["install_id"] == install_id
    assert mutate_body["profile_home"] == str(profile_dir)
    assert mutate_body["operation"] == "compress"
