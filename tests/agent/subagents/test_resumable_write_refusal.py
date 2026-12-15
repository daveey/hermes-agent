"""A control-plane 422 is a refused write, not a local crash: the gateway log must not traceback."""
import logging

from persistence.core.errors import AuthorityRefusal


def test_invalid_state_refusal_is_logged_without_traceback(tmp_path, monkeypatch, caplog):
    from agent.subagents import resumable as r

    class _Store:
        coordination = object()

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    monkeypatch.setattr("persistence_assembly.open_persistence", lambda *args, **kwargs: _Store())
    db = tmp_path / "state.db"

    def refuse(_ledger):
        raise AuthorityRefusal("invalid_params", detail="Invalid state request")

    with caplog.at_level(logging.WARNING):
        assert r._write(db, refuse) is None
    assert "resumable subagent record write failed" in caplog.text
    assert "invalid_params" in caplog.text or "Invalid state request" in caplog.text
    assert "Traceback" not in caplog.text


def test_unexpected_write_failure_still_logs_traceback(tmp_path, monkeypatch, caplog):
    from agent.subagents import resumable as r

    class _Store:
        coordination = object()

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    monkeypatch.setattr("persistence_assembly.open_persistence", lambda *args, **kwargs: _Store())

    def boom(_ledger):
        raise RuntimeError("disk exploded")

    with caplog.at_level(logging.WARNING):
        assert r._write(tmp_path / "state.db", boom) is None
    assert "resumable subagent record write failed" in caplog.text
    assert "Traceback" in caplog.text
