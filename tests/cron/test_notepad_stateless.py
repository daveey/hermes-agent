"""Notepad size caps and writes are one stateless atomic request."""
from concurrent.futures import ThreadPoolExecutor

import pytest

from cron import notepad
from tests.fixtures import cron_primary

remote_queue = cron_primary.remote_queue


@pytest.fixture
def remote_notepad(remote_queue, monkeypatch):
    monkeypatch.setattr(notepad, "NOTEPAD_FILE", None)
    return remote_queue


def test_budget_refusal_preserves_value_in_one_request(remote_notepad, monkeypatch):
    _, requests = remote_notepad
    monkeypatch.setattr(notepad, "MAX_JOB_TOTAL_BYTES", 10)
    notepad.set_note("job", "a", "é" * 4)  # nine UTF-8 bytes
    assert [path for _, path, _ in requests] == ["/exec"]
    requests.clear()
    with pytest.raises(ValueError, match="notepad full"):
        notepad.set_note("job", "a", "é" * 5)
    assert [path for _, path, _ in requests] == ["/exec"]
    assert notepad.get_note("job", "a") == "é" * 4
    notepad.set_note("job", "a", "small")
    assert notepad.get_note("job", "a") == "small"
    assert not any("/tx/" in path for _, path, _ in requests)


def test_concurrent_writers_cannot_exceed_job_budget(remote_notepad, monkeypatch):
    _, requests = remote_notepad
    monkeypatch.setattr(notepad, "MAX_JOB_TOTAL_BYTES", 10)
    # Seed the scope before starting the two clients.
    assert notepad.list_notes("job") == []

    def write(key):
        try:
            notepad.set_note("job", key, "123456")
        except ValueError:
            return False
        return True

    with ThreadPoolExecutor(max_workers=2) as pool:
        outcomes = list(pool.map(write, ("a", "b")))
    assert sorted(outcomes) == [False, True]
    assert len(notepad.list_notes("job")) == 1
    notepad.set_note("other-job", "a", "123456")
    assert not any("/tx/" in path for _, path, _ in requests)
