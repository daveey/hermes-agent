"""Lifecycle evidence must reach Aurora before either run-release write."""
from __future__ import annotations

import base64
import hashlib
import json
import os

import pytest

from hermes_cli import aurora_kanban_artifacts as artifacts
from hermes_cli import control_plane, run_exit_envelope
from tests.tools import test_kanban_tools_aurora as helpers

aurora_server = helpers.aurora_server
no_sqlite = helpers.no_sqlite


@pytest.fixture
def dispatch(aurora_server, no_sqlite, monkeypatch):
    """Exercise the registered public tool, HTTP client and no-SQLite route."""
    from tools import kanban_tools
    from tools.registry import registry

    assert kanban_tools._TOOLS
    monkeypatch.setenv("HERMES_AURORA_CP_URL", aurora_server.url)
    monkeypatch.setenv("HERMES_CP_API_TOKEN", "worker-secret")
    exits = []
    monkeypatch.setattr(run_exit_envelope, "write_run_exit_envelope", lambda *a, **k: exits.append(k))

    def call(tool, paths, *, leased=True):
        if leased:
            monkeypatch.setenv("HERMES_CONTROL_PLANE_CARD_ID", "t_aaa")
            monkeypatch.setenv("HERMES_CONTROL_PLANE_RUN_ID", aurora_server.run_id)
            monkeypatch.setenv("HERMES_CONTROL_PLANE_LEASE_TOKEN", aurora_server.lease_token)
        return json.loads(registry.dispatch(tool, {
            "task_id": "t_aaa", "summary": "Verified evidence", "artifacts": paths,
        }))

    call.exits = exits
    return call


@pytest.mark.parametrize("tool", ["kanban_complete", "kanban_request_review"])
@pytest.mark.parametrize("leased", [True, False])
def test_artifacts_uploaded_before_release(tool, leased, dispatch, aurora_server, tmp_path):
    source = tmp_path / "review.tar.gz"
    raw = b"review evidence\x00\xff"
    source.write_bytes(raw)
    result = dispatch(tool, [str(source), str(source)], leased=leased)
    assert result["ok"] is True
    assert result["attachments"] == aurora_server.attachments["t_aaa"]
    source.unlink()  # Simulate workspace cleanup: the uploaded bytes must stand alone.
    requests = aurora_server.requests
    uploads = [(i, r[3]["body"]) for i, r in enumerate(requests)
               if r[0] == "POST" and r[1].endswith("/attachments")]
    assert len(uploads) == 1
    upload_index, payload = uploads[0]
    assert base64.b64decode(payload["data_base64"]) == raw
    assert payload["filename"] == "review.tar.gz"
    assert payload["sha256"] == hashlib.sha256(raw).hexdigest()
    assert payload["content_type"] == "application/x-tar"
    assert payload["uploaded_by"]
    if leased:
        assert payload["run_id"] == aurora_server.run_id
        assert payload["lease_token"] == aurora_server.lease_token
    else:
        assert "run_id" not in payload and "lease_token" not in payload
    release_indexes = [i for i, r in enumerate(requests)
                       if (r[0] == "PATCH" and r[3]["body"].get("status"))
                       or r[1].endswith("/complete")]
    assert release_indexes and all(i > upload_index for i in release_indexes)
    client = control_plane.ControlPlaneClient(aurora_server.url, token="worker-secret")
    assert client.list_attachments("t_aaa") == result["attachments"]


@pytest.mark.parametrize("tool", ["kanban_complete", "kanban_request_review"])
@pytest.mark.parametrize("bad", ["missing", "directory", "oversize", "relative", "secret", "symlink-secret"])
def test_bad_artifact_keeps_run_and_workspace(tool, bad, dispatch, aurora_server, tmp_path):
    good = tmp_path / "good.txt"
    good.write_text("keep me")
    source = tmp_path / "bad.bin"
    if bad == "directory":
        source.mkdir()
    elif bad == "oversize":
        with source.open("wb") as stream:
            stream.truncate(artifacts.MAX_ARTIFACT_BYTES + 1)
    elif bad in ("secret", "symlink-secret"):
        secret = tmp_path / ".env"
        secret.write_text("SECRET=not-for-delivery")
        if bad == "symlink-secret":
            source.symlink_to(secret)
        else:
            source = secret
    declared = "relative.txt" if bad == "relative" else str(source)
    result = dispatch(tool, [str(good), declared])
    assert result["ok"] is False
    assert "artifact" in result["error"]
    assert aurora_server.cards["t_aaa"]["status"] == "running"
    assert aurora_server.cards["t_aaa"]["current_run_id"] == aurora_server.run_id
    assert not aurora_server.requests  # Entire declaration is checked before any write.
    assert not dispatch.exits
    assert good.read_text() == "keep me"


@pytest.mark.parametrize("tool", ["kanban_complete", "kanban_request_review"])
def test_upload_failure_never_releases_run(tool, dispatch, aurora_server, tmp_path, monkeypatch):
    source = tmp_path / "review.txt"
    source.write_text("evidence")

    def refuse(*a, **kw):
        raise control_plane.ControlPlaneError("storage unavailable", status=503)

    monkeypatch.setattr(control_plane.ControlPlaneClient, "upload_attachment", refuse)
    result = dispatch(tool, [str(source)])
    assert result["ok"] is False
    assert aurora_server.cards["t_aaa"]["status"] == "running"
    assert not aurora_server.requests
    assert not dispatch.exits
    assert source.exists()


@pytest.mark.parametrize("tool", ["kanban_complete", "kanban_request_review"])
@pytest.mark.parametrize("paths", ["one.txt", {}, [None], [""], [1]])
def test_malformed_artifacts_are_not_silently_ignored(tool, paths, dispatch, aurora_server):
    result = dispatch(tool, paths)
    assert result["ok"] is False
    assert not aurora_server.requests
    assert not dispatch.exits


@pytest.mark.parametrize("tool", ["kanban_complete", "kanban_request_review"])
@pytest.mark.parametrize("size", [0, artifacts.MAX_ARTIFACT_BYTES])
def test_artifact_size_boundaries(tool, size, dispatch, aurora_server, tmp_path):
    source = tmp_path / "boundary.bin"
    with source.open("wb") as stream:
        stream.truncate(size)
    result = dispatch(tool, [str(source)])
    assert result["ok"] is True
    payload = next(r[3]["body"] for r in aurora_server.requests
                   if r[0] == "POST" and r[1].endswith("/attachments"))
    assert len(base64.b64decode(payload["data_base64"])) == size


@pytest.mark.parametrize("tool", ["kanban_complete", "kanban_request_review"])
def test_growth_during_read_is_bounded(tool, dispatch, aurora_server, tmp_path, monkeypatch):
    source = tmp_path / "growing.bin"
    source.write_bytes(b"1234")
    original_open = os.open
    monkeypatch.setattr(artifacts, "MAX_ARTIFACT_BYTES", 4)

    def grow_then_open(path, *args, **kw):
        if str(path) in (str(source), source.name):
            with source.open("ab") as writer:
                writer.write(b"5")
        return original_open(path, *args, **kw)

    monkeypatch.setattr(os, "open", grow_then_open)
    monkeypatch.setattr(os, "supports_dir_fd", {*os.supports_dir_fd, grow_then_open})
    result = dispatch(tool, [str(source)])
    assert result["ok"] is False
    assert "grew beyond" in result["error"]
    assert not aurora_server.requests
    assert not dispatch.exits


@pytest.mark.parametrize("tool", ["kanban_complete", "kanban_request_review"])
@pytest.mark.parametrize("replacement", ["symlink", "parent-symlink", "regular", "fifo"])
def test_replacement_after_validation_is_refused(
    tool, replacement, dispatch, aurora_server, tmp_path, monkeypatch,
):
    if replacement == "fifo" and not hasattr(os, "mkfifo"):
        pytest.skip("requires POSIX fifo")
    directory = tmp_path / "evidence"
    directory.mkdir()
    source = directory / "review.txt"
    source.write_text("review")
    secret = tmp_path / ".env"
    secret.write_text("synthetic secret")
    original_open = artifacts._open_source

    def swap(path):
        if replacement == "parent-symlink":
            directory.rename(tmp_path / "old-evidence")
            elsewhere = tmp_path / "elsewhere"
            elsewhere.mkdir()
            (elsewhere / source.name).write_text("synthetic secret")
            directory.symlink_to(elsewhere, target_is_directory=True)
        else:
            source.rename(directory / "original.txt")
            if replacement == "symlink":
                source.symlink_to(secret)
            elif replacement == "fifo":
                os.mkfifo(source)
            else:
                source.write_text("replacement bytes")
        return original_open(path)

    monkeypatch.setattr(artifacts, "_open_source", swap)
    result = dispatch(tool, [str(source)])
    assert result["ok"] is False
    assert not aurora_server.requests
    assert not dispatch.exits


@pytest.mark.parametrize("tool", ["kanban_complete", "kanban_request_review"])
def test_safe_symlink_and_home_expansion(tool, dispatch, aurora_server, tmp_path, monkeypatch):
    source = tmp_path / "review.txt"
    source.write_bytes(b"evidence")
    link = tmp_path / "link.txt"
    link.symlink_to(source)
    monkeypatch.setenv("HOME", str(tmp_path))
    result = dispatch(tool, ["~/link.txt", str(source)])
    assert result["ok"] is True
    assert len(aurora_server.attachments["t_aaa"]) == 1

