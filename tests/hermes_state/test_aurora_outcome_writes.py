"""Regression tests for Aurora primary outcome writes in hermes_state_outcome."""

from __future__ import annotations

from unittest.mock import MagicMock

import pytest

import hermes_state_outcome as hso
from hermes_cli import aurora_sessions


def test_aurora_declare_outcome_preserves_status_and_refreshes(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[tuple[str, object]] = []
    prior_status = {
        "status_version": 1,
        "kind": "waiting",
        "revision": 7,
        "generation": 10,
        "identity": {"gateway": "hub", "profile": "default", "session_id": "s1", "owner_epoch": "lineage:s1"},
        "coverage": {"state": "complete", "reasons": []},
        "presentation": {"stripe": "waiting", "reason_codes": ["linked_work_open"]},
    }
    refreshed_outcome = {
        "kind": "done",
        "summary": "finished cleanly",
        "source": "declared",
        "status": {**prior_status, "kind": "done", "revision": 8, "presentation": {"stripe": "done", "reason_codes": ["work_settled"]}},
    }

    monkeypatch.setattr(aurora_sessions, "is_aurora_primary_enabled", lambda: True)
    monkeypatch.setattr(
        aurora_sessions,
        "get_session_outcome",
        lambda sid: {"session_id": sid, "outcome": {"kind": "waiting", "status": prior_status}, "muted": False},
    )

    def fake_set(sid: str, outcome: dict) -> dict:
        calls.append(("set", (sid, dict(outcome))))
        return {"session_id": sid, "outcome": outcome}

    def fake_refresh(sid: str, *, trigger: str = "derived", profile_name=None, process_evidence=None) -> dict:
        calls.append(("refresh", (sid, trigger)))
        return {"session_id": sid, "outcome": refreshed_outcome, "changed": True}

    monkeypatch.setattr(aurora_sessions, "set_session_outcome", fake_set)
    monkeypatch.setattr(aurora_sessions, "refresh_session_outcome", fake_refresh)

    result = hso.declare_outcome("s1", {"kind": "done", "summary": "finished cleanly"})
    assert result == refreshed_outcome
    assert [c[0] for c in calls] == ["set", "refresh"]
    written_sid, written_payload = calls[0][1]
    assert written_sid == "s1"
    assert written_payload["status"] == prior_status
    assert written_payload["source"] == "declared"
    assert calls[1][1] == ("s1", "declared")


def test_aurora_refresh_outcome_delegates_to_control_plane(monkeypatch: pytest.MonkeyPatch) -> None:
    expected = {
        "kind": "done",
        "source": "turn_end",
        "status": {"status_version": 1, "kind": "done", "presentation": {"stripe": "done", "reason_codes": ["work_settled"]}},
    }
    mock_refresh = MagicMock(return_value={"session_id": "s2", "outcome": expected, "changed": True})
    monkeypatch.setattr(aurora_sessions, "is_aurora_primary_enabled", lambda: True)
    monkeypatch.setattr(aurora_sessions, "get_session", lambda sid, **kw: {"id": sid, "parent_session_id": None})
    monkeypatch.setattr(aurora_sessions, "refresh_session_outcome", mock_refresh)

    result = hso.refresh_outcome("s2", "turn_end")
    assert result == expected
    mock_refresh.assert_called_once()
    assert mock_refresh.call_args.args == ("s2",)
    assert mock_refresh.call_args.kwargs["trigger"] == "turn_end"
    evidence = mock_refresh.call_args.kwargs["process_evidence"]
    assert set(evidence) & {"processes", "processes_error"} and evidence["process_source"]
