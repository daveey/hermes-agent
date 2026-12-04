"""Resume must carry the authoritative pending list, not rely on an earlier push."""
import pytest

from tests.tui_gateway.test_prompt_submission_identity import _pending, _submit
from tests.tui_gateway.test_prompt_submission_identity import live as live  # noqa: PLC0414
from tui_gateway import server


def test_reconnect_resume_includes_started_and_queued_identities(live):
    sid, key, _, _, emitted = live
    assert _submit(sid, "first", "first-id")["result"]["status"] == "started"
    assert _submit(sid, "next", "next-id", queued=True)["result"]["status"] == "queued"
    expected = _pending(emitted)
    emitted.clear()
    response = server.handle_request({"id": "resume", "method": "session.resume", "params": {"session_id": key}})
    assert response["result"]["info"].get("pending_submissions") == expected, response
    assert server._session_info(None, server._sessions[sid]).get("pending_submissions") == expected


@pytest.mark.parametrize("unknown", ["_submission_reconciliation_unknown", "_submission_owner_unresolved"])
def test_resume_omits_pending_absence_when_owner_reconciliation_unknown(live, unknown):
    sid, key, session, _, _ = live
    assert _submit(sid, "first", "first-id")["result"]["status"] == "started"
    session[unknown] = True if unknown.endswith("unknown") else {"owner-id"}
    response = server.handle_request({"id": "resume", "method": "session.resume", "params": {"session_id": key}})
    assert "pending_submissions" not in response["result"]["info"]
    assert "pending_submissions" not in server._session_info(None, session)
