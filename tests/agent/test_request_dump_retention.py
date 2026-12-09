"""Provider throttling never persists request/response content; diagnostics stay bounded."""
import json
import os
import time
from types import SimpleNamespace

import httpx
import openai
import pytest

from agent.agent_runtime_helpers import dump_api_request_debug


def _agent(tmp_path):
    return SimpleNamespace(
        api_mode="chat_completions", client=SimpleNamespace(api_key="test-key"),
        session_id="dump-test", base_url="https://example.com/v1", logs_dir=tmp_path,
        _mask_api_key_for_logs=lambda key: "***", _vprint=lambda text: None,
        log_prefix="", verbose_logging=True,
    )


@pytest.mark.parametrize("shape", ["direct", "response", "cause", "status", "botocore", "body", "http200", "statusless"])
def test_429_dump_has_metadata_but_no_request_or_response_content(tmp_path, monkeypatch, capsys, shape):
    secret = "private conversation text that must never reach disk or stdout"
    response = httpx.Response(429, request=httpx.Request("POST", "https://example.com"), text=secret)
    error = openai.RateLimitError(secret, response=response, body={"echo": secret})
    if shape != "direct":
        wrapped = Exception(secret)
        attributes = {
            "response": {"response": response}, "cause": {"__cause__": error}, "status": {"status": 429},
            "botocore": {"response": {"ResponseMetadata": {"HTTPStatusCode": 429}}},
            "body": {"body": {"error": {"code": 429, "message": secret}}},
            "http200": {"status_code": 200, "body": {"error": {"code": 429, "message": secret}}},
            "statusless": {},
        }
        for key, value in attributes[shape].items():
            setattr(wrapped, key, value)
        error = wrapped
        if shape == "statusless":
            error = type("RateLimitError", (Exception,), {})(secret)
    monkeypatch.setenv("HERMES_DUMP_REQUEST_STDOUT", "1")
    path = dump_api_request_debug(
        _agent(tmp_path), {"model": "example-model", "messages": [{"role": "user", "content": secret}],
                           "tools": [{"description": secret}]}, reason="max_retries_exhausted", error=error,
    )
    assert path is not None
    raw = path.read_text()
    payload = json.loads(raw)
    assert "body" not in payload["request"]
    assert payload["request"]["body_omitted"] == "rate_limit"
    assert payload["request"]["model"] == "example-model"
    assert payload["error"]["status_code"] in (429, 200, None)
    assert secret not in raw
    assert secret not in capsys.readouterr().out


def _seed_dump(path):
    path.write_text(json.dumps({"timestamp": "2026-12-01", "session_id": "s", "reason": "preflight", "request": {}}))


def test_dump_prunes_by_age_and_count_without_touching_other_files(tmp_path):
    now = time.time()
    old = tmp_path / "request_dump_expired.json"
    _seed_dump(old)
    os.utime(old, (now - 8 * 86400, now - 8 * 86400))
    # Newer prefix-colliding transcripts must not consume dump retention slots.
    for i in range(3):
        (tmp_path / f"request_dump_transcript_{i}.json").write_text(json.dumps({"messages": ["retained"]}))
    for i in range(101):
        path = tmp_path / f"request_dump_recent_{i:03}.json"
        _seed_dump(path)
        os.utime(path, (now - 200 + i, now - 200 + i))
    other = tmp_path / "other.json"
    other.write_text("untouched")
    directory = tmp_path / "request_dump_directory.json"
    directory.mkdir()

    path = dump_api_request_debug(_agent(tmp_path), {"messages": []}, reason="preflight")
    assert path is not None and path.exists()
    assert not old.exists()
    assert not (tmp_path / "request_dump_recent_000.json").exists()
    assert not (tmp_path / "request_dump_recent_001.json").exists()
    assert (tmp_path / "request_dump_recent_002.json").exists()
    assert sum(p.is_file() and not p.is_symlink() for p in tmp_path.glob("request_dump_*.json")) == 103
    assert other.read_text() == "untouched"
    assert directory.is_dir()


def test_age_limit_is_independent_and_transcript_prefix_is_not_deletion_authority(tmp_path):
    old = tmp_path / "request_dump_old.json"
    _seed_dump(old)
    transcript = tmp_path / "request_dump_transcript.json"
    transcript.write_text(json.dumps({"timestamp": "2026-12-01", "reason": "preflight", "request": {},
                                      "session_id": "request_dump_transcript", "messages": ["retained"]}))
    corrupt = tmp_path / "request_dump_unknown.json"
    corrupt.write_text("not-json")
    incomplete = tmp_path / "request_dump_incomplete.json"
    incomplete.write_text(json.dumps({"timestamp": "2026-12-01", "session_id": "s", "reason": "preflight"}))
    nonobject = tmp_path / "request_dump_nonobject.json"
    nonobject.write_text("[]")
    scalar = tmp_path / "request_dump_scalar.json"
    scalar.write_text("null")
    for path in (old, transcript, corrupt, incomplete, nonobject, scalar):
        stamp = time.time() - 8 * 86400
        os.utime(path, (stamp, stamp))
    result = dump_api_request_debug(_agent(tmp_path), {"messages": []}, reason="preflight")
    assert result is not None and result.exists()
    assert not old.exists()
    assert json.loads(transcript.read_text())["messages"] == ["retained"]
    assert corrupt.read_text() == "not-json"
    assert "request" not in json.loads(incomplete.read_text())
    assert nonobject.read_text() == "[]"
    assert scalar.read_text() == "null"


def test_non_throttling_dump_retains_body_and_retention_failure_is_best_effort(tmp_path, monkeypatch):
    from pathlib import Path
    original = Path.unlink

    def refuse_dump_unlink(path, *args, **kwargs):
        if path.name == "request_dump_old.json":
            raise PermissionError("retained by filesystem")
        return original(path, *args, **kwargs)

    old = tmp_path / "request_dump_old.json"
    _seed_dump(old)
    stamp = time.time() - 8 * 86400
    os.utime(old, (stamp, stamp))
    monkeypatch.setattr(Path, "unlink", refuse_dump_unlink)
    error = Exception("invalid request")
    error.status_code = 400
    path = dump_api_request_debug(_agent(tmp_path), {"model": "m", "messages": ["diagnostic"]},
                                  reason="bad_request", error=error)
    assert path is not None and old.exists()
    payload = json.loads(path.read_text())
    assert payload["request"]["body"]["messages"] == ["diagnostic"]
    assert payload["error"]["message"] == "invalid request"


@pytest.mark.require_symlinks
def test_retention_does_not_follow_symlinks(tmp_path):
    target = tmp_path / "target.json"
    _seed_dump(target)
    link = tmp_path / "request_dump_link.json"
    link.symlink_to(target)
    stamp = time.time() - 8 * 86400
    os.utime(target, (stamp, stamp))
    assert dump_api_request_debug(_agent(tmp_path), {}, reason="preflight") is not None
    assert link.is_symlink() and target.exists()
