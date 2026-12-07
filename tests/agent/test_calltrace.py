"""Behavioral contracts for the dependency-free, out-of-band call trace."""

from copy import deepcopy
from hashlib import sha256
import json

import pytest

from agent.calltrace import Trace, canonical, trace_dir


def rows(directory, name):
    return [json.loads(line) for line in (directory / name).read_text().splitlines()]


def test_dedup_prefix_delta_exact_rebuild_and_resume(tmp_path):
    directory = tmp_path / "trace"
    payload = {"model": "example", "messages": [{"role": "user", "content": "雪"}],
               "tools": [{"name": "read", "parameters": {"type": "object"}}]}
    trace = Trace(directory)
    first = trace.record_request(payload, turn=1)
    trace.record_response(first, ok=False, status=429, latency_s=0.1, error={"message": "limited"})
    second = trace.record_request(payload, turn=1)
    trace.record_response(second, ok=True, status=200, output=[{"text": "done"}], usage={"input": 2})
    payload["messages"].append({"role": "assistant", "content": "done"})
    trace = Trace(directory)
    third = trace.record_request(payload, turn=2)
    assert (first, second, third) == (1, 2, 3)
    assert trace.rebuild(third) == payload
    payload["messages"][0]["content"] = "caller mutation"
    assert trace.rebuild(first)["messages"][0]["content"] == "雪"
    records = rows(directory, "requests.jsonl")
    requests = [row for row in records if row["kind"] == "request"]
    assert [row["keep"] for row in requests] == [0, 1, 1]
    assert requests[1]["add"] == []
    blobs = rows(directory, "blobs.jsonl")
    assert len(blobs) == len({row["h"] for row in blobs})
    assert len(blobs) == 4  # user, frame, response item, appended assistant
    for request in requests:
        raw = canonical(trace.rebuild(request["n"]))
        assert request["sha"] == sha256(raw).hexdigest()
        assert request["bytes"] == len(raw)
    assert records[1]["status"] == 429 and not records[1]["ok"]
    assert records[3]["usage"] == {"input": 2}
    assert records[3]["output"] == [blobs[2]["h"]]


def test_cache_points_move_without_new_blobs_or_message_edit(tmp_path):
    trace = Trace(tmp_path)
    payload = {"messages": [
        {"role": "user", "content": [{"type": "text", "text": "first",
                                       "cache_control": {"type": "ephemeral"}}]},
        {"role": "assistant", "content": [{"type": "text", "text": "second"}]},
    ], "system": [{"type": "text", "text": "system", "cache_control": {"type": "ephemeral"}}]}
    before = deepcopy(payload)
    first = trace.record_request(payload)
    initial_blobs = rows(tmp_path, "blobs.jsonl")
    control = payload["messages"][0]["content"][0].pop("cache_control")
    payload["messages"][1]["content"][0]["cache_control"] = control
    second = trace.record_request(payload)
    assert rows(tmp_path, "blobs.jsonl") == initial_blobs
    assert not trace.record_edit(before["messages"], payload["messages"])
    assert trace.rebuild(first) == before
    assert trace.rebuild(second) == payload
    requests = rows(tmp_path, "requests.jsonl")
    assert requests[1]["keep"] == 2 and requests[1]["add"] == []
    assert requests[0]["cache_points"] != requests[1]["cache_points"]
    assert requests[0]["sha"] != requests[1]["sha"]
    assert before["messages"][0]["content"][0]["cache_control"] == {"type": "ephemeral"}


def test_cache_ttl_and_frame_markers_are_lossless_and_separate(tmp_path):
    trace = Trace(tmp_path)
    payload = {"input": [], "tools": [{"name": "read", "cache_control": {"type": "ephemeral", "ttl": "1h"}}],
               "system": {"cache_control": {"type": "persistent"}, "text": "system"}}
    first = trace.record_request(payload)
    initial = rows(tmp_path, "blobs.jsonl")
    payload["tools"][0]["cache_control"]["ttl"] = "5m"
    second = trace.record_request(payload)
    assert rows(tmp_path, "blobs.jsonl") == initial
    assert trace.rebuild(first)["tools"][0]["cache_control"]["ttl"] == "1h"
    assert Trace(tmp_path).rebuild(second) == payload
    assert initial[0]["v"]["system"]["cache_control"] == {"type": "persistent"}


def test_frame_changes_and_input_key_reset_delta(tmp_path):
    trace = Trace(tmp_path)
    first = trace.record_request({"model": "one", "messages": [1, 2]})
    second = trace.record_request({"model": "two", "messages": [1, 3]})
    third = trace.record_request({"model": "two", "input": [1, 3]})
    assert trace.rebuild(first) == {"model": "one", "messages": [1, 2]}
    assert trace.rebuild(second) == {"model": "two", "messages": [1, 3]}
    assert trace.rebuild(third) == {"model": "two", "input": [1, 3]}
    records = rows(tmp_path, "requests.jsonl")
    assert [row["keep"] for row in records] == [0, 1, 0]
    assert records[0]["frame"] != records[1]["frame"]


def test_edits_preserve_order_multiplicity_and_request_base(tmp_path):
    trace = Trace(tmp_path)
    trace.record_request({"messages": [1, 1, 2]})
    assert trace.record_edit([1, 1, 2], [2, 1], turn=3, when="post_tool")
    assert trace.record_edit([2, 1], [1, 2])  # order-only rewrite is still an edit
    n = Trace(tmp_path).record_request({"messages": [1, 1, 2, 3]})
    records = rows(tmp_path, "requests.jsonl")
    edit = records[1]
    assert edit["turn"] == 3 and edit["when"] == "post_tool"
    assert edit["removed"] == [sha256(canonical(1)).hexdigest()]
    assert edit["added"] == []
    assert edit["after"] == [sha256(canonical(i)).hexdigest() for i in [2, 1]]
    assert records[-1]["n"] == n and records[-1]["keep"] == 3


@pytest.mark.parametrize("target", ["blob", "sha", "bytes", "keep", "items", "cache_points"])
def test_corruption_is_rejected(tmp_path, target):
    trace = Trace(tmp_path)
    trace.record_request({"messages": [{"role": "user", "content": "x"}]})
    filename = "blobs.jsonl" if target == "blob" else "requests.jsonl"
    records = rows(tmp_path, filename)
    if target == "blob":
        records[0]["v"] = "tampered"
    else:
        records[0][target] = {"sha": "0" * 64, "bytes": 1, "keep": 1,
                              "items": 8, "cache_points": [999]}[target]
    (tmp_path / filename).write_text("".join(json.dumps(row) + "\n" for row in records))
    with pytest.raises(ValueError):
        Trace(tmp_path)


@pytest.mark.parametrize("kind,field,value", [
    ("request", "kind", "corrupt"),
    ("response", "output", ["0" * 64]),
    ("response", "output", "not a list"),
    ("response", "n", 99),
    ("response", "n", True),
    ("response", "ok", "yes"),
    ("response", "status", "200"),
    ("response", "latency_s", -1),
    ("response", "ts", None),
    ("edit", "after", ["0" * 64]),
    ("edit", "removed", ["0" * 64]),
    ("edit", "added", ["0" * 64]),
    ("edit", "after", "not a list"),
    ("edit", "when", None),
    ("edit", "ts", None),
])
def test_resume_refuses_complete_corrupt_outcomes_without_appending(tmp_path, kind, field, value):
    trace = Trace(tmp_path)
    n = trace.record_request({"messages": ["original"]})
    trace.record_response(n, ok=True, output=[{"text": "answer"}])
    trace.record_edit(["original"], ["replacement"])
    path = tmp_path / "requests.jsonl"
    records = rows(tmp_path, "requests.jsonl")
    record = next(row for row in records if row["kind"] == kind)
    record[field] = value
    path.write_text("".join(json.dumps(row) + "\n" for row in records))
    before = path.read_bytes()
    with pytest.raises((ValueError, KeyError)):
        Trace(tmp_path)
    assert path.read_bytes() == before


@pytest.mark.parametrize("kind,field", [("response", "output"), ("response", "ok"),
                                        ("edit", "removed"), ("edit", "after")])
def test_resume_refuses_incomplete_committed_schema(tmp_path, kind, field):
    trace = Trace(tmp_path)
    n = trace.record_request({"messages": []})
    trace.record_response(n, ok=False)
    trace.record_edit([1], [])
    path = tmp_path / "requests.jsonl"
    records = rows(tmp_path, "requests.jsonl")
    del next(row for row in records if row["kind"] == kind)[field]
    path.write_text("".join(json.dumps(row) + "\n" for row in records))
    with pytest.raises((ValueError, KeyError)):
        Trace(tmp_path)


def test_resume_repairs_only_uncommitted_final_lines(tmp_path):
    trace = Trace(tmp_path)
    trace.record_request({"messages": ["one"]})
    for filename in ["blobs.jsonl", "requests.jsonl"]:
        with (tmp_path / filename).open("ab") as stream:
            stream.write(b'{"incomplete":')
    trace = Trace(tmp_path)
    second = trace.record_request({"messages": ["one", "two"]})
    assert second == 2
    assert Trace(tmp_path).rebuild(second) == {"messages": ["one", "two"]}
    assert rows(tmp_path, "requests.jsonl")[-1]["keep"] == 1
    with (tmp_path / "requests.jsonl").open("ab") as stream:
        stream.write(b'{bad json}\n')
    with pytest.raises(ValueError):
        Trace(tmp_path)


def test_invalid_request_and_unmatched_response(tmp_path):
    trace = Trace(tmp_path)
    with pytest.raises(ValueError, match="messages or input"):
        trace.record_request({"input": "not a list"})
    with pytest.raises(ValueError, match="matching"):
        trace.record_response(1, ok=True)
    with pytest.raises(ValueError):
        trace.record_request({"messages": [float("nan")]})


@pytest.mark.parametrize("filename", ["blobs.jsonl", "requests.jsonl"])
def test_partial_io_failure_stops_writer_until_reopen(tmp_path, monkeypatch, filename):
    from agent import calltrace

    trace = Trace(tmp_path)
    trace.record_request({"messages": ["original"]})
    append = calltrace._append

    def failed_append(path, record):
        if path.name == filename:
            with path.open("ab") as stream:
                stream.write(b'{"partial":')
            raise OSError("disk full")
        append(path, record)

    monkeypatch.setattr(calltrace, "_append", failed_append)
    with pytest.raises(OSError, match="disk full"):
        trace.record_request({"messages": ["new"]})
    damaged = (tmp_path / filename).read_bytes()
    with pytest.raises(OSError, match="disabled"):
        trace.record_request({"messages": ["newer"]})
    assert (tmp_path / filename).read_bytes() == damaged
    assert trace.rebuild(1) == {"messages": ["original"]}
    monkeypatch.setattr(calltrace, "_append", append)
    recovered = Trace(tmp_path)
    n = recovered.record_request({"messages": ["after recovery"]})
    assert n == 2 and recovered.rebuild(n) == {"messages": ["after recovery"]}


def test_missing_blob_and_missing_request_rejected(tmp_path):
    trace = Trace(tmp_path)
    trace.record_request({"messages": ["original"]})
    with pytest.raises(KeyError):
        trace.rebuild(2)
    blobs = rows(tmp_path, "blobs.jsonl")
    (tmp_path / "blobs.jsonl").write_text(json.dumps(blobs[-1]) + "\n")
    with pytest.raises(KeyError):
        Trace(tmp_path)


def test_threaded_attempt_numbers_and_dedup(tmp_path):
    from concurrent.futures import ThreadPoolExecutor

    trace = Trace(tmp_path)
    payload = {"messages": ["same"]}
    with ThreadPoolExecutor(max_workers=4) as pool:
        numbers = list(pool.map(lambda _: trace.record_request(payload), range(12)))
    assert sorted(numbers) == list(range(1, 13))
    assert len(rows(tmp_path, "blobs.jsonl")) == 2
    resumed = Trace(tmp_path)
    assert all(resumed.rebuild(n) == payload for n in numbers)


def test_out_of_band_profile_path_and_unsafe_placement(tmp_path, monkeypatch):
    work = tmp_path / "project"
    work.mkdir()
    monkeypatch.chdir(work)
    home = tmp_path / "profile"
    session = home / "sessions" / "session_1"
    assert trace_dir(session) == home / "trace" / "session_1"
    assert not (home / "trace").exists()
    assert trace_dir(work / "local-session", home=home) == home / "trace" / "local-session"
    with pytest.raises(ValueError, match="explicit profile home"):
        trace_dir(work / "local-session")
    with pytest.raises(ValueError, match="outside"):
        trace_dir(session, home=work)
    with pytest.raises(ValueError, match="outside"):
        trace_dir(session, home=session)
    home.mkdir()
    (home / "trace").symlink_to(work, target_is_directory=True)
    with pytest.raises(ValueError, match="outside"):
        trace_dir(session)
