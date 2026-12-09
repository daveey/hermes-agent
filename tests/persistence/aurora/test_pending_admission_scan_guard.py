"""Profile-wide pending scans refuse history reads before either transport."""

import pytest

from tests.persistence.aurora.test_runtime_physical import Wire
from tests.persistence.aurora.test_selective_admission_reads import page, repo, row


@pytest.mark.parametrize("physical", [False, True])
@pytest.mark.parametrize("statuses", [None, (), ("terminal",), ("queued", "terminal"), ("invalid",)])
def test_runtime_scan_rejects_unbounded_statuses_without_transport(tmp_path, physical, statuses):
    wire = Wire([page([])])
    with pytest.raises(ValueError, match="non-empty subset"):
        repo(tmp_path, wire, physical)._list_runtime_raw(statuses=statuses)
    assert wire.calls == []


@pytest.mark.parametrize("physical", [False, True])
@pytest.mark.parametrize("statuses", [("queued",), ("started",), ("unknown",),
                                      ("unknown", "queued", "started", "queued")])
def test_runtime_scan_preserves_single_pass_status_filter_on_every_page(tmp_path, physical, statuses):
    wire = Wire([page([row(2, status=statuses[0])], True), page([row(9, status=statuses[0])])])
    result = repo(tmp_path, wire, physical)._list_runtime_raw(statuses=iter(statuses))
    assert [r["admission_id"] for r in result] == ["a2", "a9"]
    assert len(wire.calls) == 2
    expected = sorted(set(statuses))
    for index, (method, path, kwargs) in enumerate(wire.calls):
        assert method == ("POST" if physical else "GET")
        assert path == ("/v1/coordination/runtime/admissions/read" if physical else "/v1/runtime/admissions")
        sent = kwargs["body" if physical else "query"]
        assert sent["statuses"] == (expected if physical else ",".join(expected))
        assert sent.get("after_seq") == (2 if index else None)


@pytest.mark.parametrize("physical", [False, True])
def test_runtime_scan_rejects_exhausted_status_iterator(tmp_path, physical):
    wire = Wire([page([])])
    with pytest.raises(ValueError, match="non-empty subset"):
        repo(tmp_path, wire, physical)._list_runtime_raw(statuses=iter(()))
    assert wire.calls == []
