"""Aurora unfinalized_webhook_admissions queries webhook sessions instead of scanning all terminal admissions."""
from __future__ import annotations

from persistence import ProfileScope
from persistence.aurora._admissions import AuroraAdmissions
from persistence.aurora._base import Context
from persistence.aurora._transport import AuroraTransport


class _FakeWire:
    def __init__(self, *, sessions=None, admissions_by_session=None):
        self.calls: list[tuple[str, str, dict]] = []
        self._sessions = list(sessions or [])
        self._admissions_by_session = dict(admissions_by_session or {})

    def request(self, method: str, path: str, **kwargs):
        self.calls.append((method, path, kwargs))
        if path == "/v1/runtime/admissions":
            raise AssertionError("unfinalized_webhook_admissions must not scan /v1/runtime/admissions")
        if path == "/v1/sessions":
            return {"sessions": self._sessions}
        if path.startswith("/v1/sessions/") and path.endswith("/admissions"):
            sid = path.split("/")[3]
            return {
                "admissions": self._admissions_by_session.get(sid, []),
                "has_more": False,
                "next_after_seq": None,
            }
        raise AssertionError(f"unexpected request: {method} {path}")


def _repo(tmp_path, wire: _FakeWire) -> AuroraAdmissions:
    ctx = Context(AuroraTransport(wire), ProfileScope(profile_dir=tmp_path, name="default"), False)
    return AuroraAdmissions(ctx)


def test_no_webhook_sessions_skips_admission_scan(tmp_path):
    wire = _FakeWire(sessions=[])
    repo = _repo(tmp_path, wire)

    assert repo.unfinalized_webhook_admissions() == []
    assert len(wire.calls) == 1
    method, path, kwargs = wire.calls[0]
    assert (method, path) == ("GET", "/v1/sessions")
    assert kwargs["query"]["sources"] == "webhook"
    assert kwargs["query"]["archived"] == "include"
    assert kwargs["query"]["include_hidden"] == "true"


def test_open_webhook_sessions_only_read_per_session_admissions(tmp_path):
    wire = _FakeWire(
        sessions=[
            {"id": "wh-ended", "source": "webhook", "ended_at": "2026-12-09T00:00:00+00:00"},
            {"id": "wh-open", "source": "webhook", "ended_at": None},
        ],
        admissions_by_session={
            "wh-open": [
                {
                    "seq": 1,
                    "admission_id": "adm-queued",
                    "request_id": "r1",
                    "principal_id": "p",
                    "session_id": "wh-open",
                    "payload": {"native_text_v1": {"source": {"platform": "webhook"}}},
                    "intent": "queue",
                    "status": "queued",
                    "outcome": None,
                    "owner_epoch": 1,
                    "generation": 1,
                },
                {
                    "seq": 2,
                    "admission_id": "adm-auto",
                    "request_id": "r2",
                    "principal_id": "p",
                    "session_id": "wh-open",
                    "payload": {
                        "native_text_v1": {"source": {"platform": "webhook"}, "automation": {"kind": "watch"}}
                    },
                    "intent": "queue",
                    "status": "terminal",
                    "outcome": "completed",
                    "owner_epoch": 1,
                    "generation": 1,
                },
                {
                    "seq": 3,
                    "admission_id": "adm-gen0",
                    "request_id": "r3",
                    "principal_id": "p",
                    "session_id": "wh-open",
                    "payload": {"native_text_v1": {"source": {"platform": "webhook"}}},
                    "intent": "queue",
                    "status": "terminal",
                    "outcome": "completed",
                    "owner_epoch": 1,
                    "generation": 0,
                },
                {
                    "seq": 4,
                    "admission_id": "adm-match",
                    "request_id": "r4",
                    "principal_id": "p",
                    "session_id": "wh-open",
                    "payload": {"native_text_v1": {"source": {"platform": "webhook"}}},
                    "intent": "queue",
                    "status": "terminal",
                    "outcome": "completed",
                    "owner_epoch": 1,
                    "generation": 2,
                },
            ],
        },
    )
    repo = _repo(tmp_path, wire)

    assert repo.unfinalized_webhook_admissions() == ["adm-match"]
    assert [(m, p) for m, p, _ in wire.calls] == [
        ("GET", "/v1/sessions"),
        ("GET", "/v1/sessions/wh-open/admissions"),
    ]
    assert wire.calls[1][2]["query"]["pending_only"] == "false"
