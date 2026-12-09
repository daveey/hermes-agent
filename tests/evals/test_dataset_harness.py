"""Offline contracts for the shared decision harness; no model results are implied."""

import json
import runpy
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from evals._harness.cli import main
from evals._harness.dataset import Case, DatasetError, load_dataset, resolve_dataset
from evals._harness.responses import (
    InferenceError,
    OpenAISettings,
    ResponsesAdapter,
    parse_completion,
)
from evals._harness.runner import load_arms, run_evaluation
from evals._harness.scoring import grade_json


@pytest.fixture
def row():
    return {"id": "scenario-1", "prompt": "Choose a JSON action for this scenario.",
            "role": "planner", "category": "ownership", "source": "offline-fixture",
            "expected": {"action": "defer", "owner": None}}


def write_rows(path, rows):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")
    return path


def envelope(text):
    return {"id": "fixture-response", "status": "completed", "usage": {"input_tokens": 3},
            "output": [{"type": "reasoning", "summary": []},
                       {"type": "message", "role": "assistant", "content": [
                           {"type": "output_text", "text": text}]}]}


def test_loader_and_explicit_resolution(tmp_path, row):
    path = write_rows(tmp_path / "private.jsonl", [row])
    cases = load_dataset(path)
    assert cases == (Case(**row),)
    assert resolve_dataset(str(path), tmp_path / "ignored") == path.resolve()
    assert resolve_dataset("private", tmp_path) == path.resolve()


def test_installed_state_resolution_and_override(tmp_path, monkeypatch, row):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "home"))
    installed = write_rows(tmp_path / "home/evals/datasets/kanban-v1.jsonl", [row])
    checkout = write_rows(tmp_path / "home/repos/hermes-state/home/evals/datasets/kanban-v1.jsonl", [row])
    assert resolve_dataset("kanban-v1") == installed.resolve()
    installed.unlink()
    assert resolve_dataset("kanban-v1") == checkout.resolve()
    with pytest.raises(DatasetError, match="not found"):
        resolve_dataset("kanban-v1", tmp_path / "missing-override")
    override = write_rows(tmp_path / "override/kanban-v1.jsonl", [row])
    assert resolve_dataset("kanban-v1", override.parent) == override.resolve()


@pytest.mark.parametrize("name", ["../kanban-v1", "missing.jsonl", "a/b", "x;touch marker", ""])
def test_bad_or_missing_dataset_does_not_become_command(tmp_path, name):
    with pytest.raises(DatasetError):
        resolve_dataset(name, tmp_path)
    assert not (tmp_path / "marker").exists()


@pytest.mark.parametrize("change", [
    {"id": ""}, {"prompt": 2}, {"role": None}, {"category": []}, {"source": {}},
    {"expected": []}, {"expected": {}}, {"command": "touch marker"},
])
def test_loader_rejects_invalid_schema(tmp_path, row, change):
    path = write_rows(tmp_path / "bad.jsonl", [{**row, **change}])
    with pytest.raises(DatasetError, match=r"bad.jsonl:1:"):
        load_dataset(path)


@pytest.mark.parametrize("raw", ["", "\n \n", "not json\n", "[]\n",
                                  '{"id":"x","id":"y"}\n'])
def test_loader_rejects_empty_malformed_and_duplicate_json_keys(tmp_path, raw):
    path = tmp_path / "bad.jsonl"
    path.write_text(raw, encoding="utf-8")
    with pytest.raises(DatasetError):
        load_dataset(path)


def test_loader_rejects_duplicate_ids_missing_fields_and_nonfinite(tmp_path, row):
    path = write_rows(tmp_path / "bad.jsonl", [row, row])
    with pytest.raises(DatasetError, match="duplicate case id"):
        load_dataset(path)
    missing = dict(row)
    del missing["source"]
    write_rows(path, [missing])
    with pytest.raises(DatasetError, match="requires exactly"):
        load_dataset(path)
    for value in ("NaN", "Infinity", "1e999"):
        path.write_text(json.dumps(row).replace('"defer"', value), encoding="utf-8")
        with pytest.raises(DatasetError, match="non-finite"):
            load_dataset(path)


def test_bom_blank_lines_and_unreadable_input(tmp_path, row):
    path = tmp_path / "valid.jsonl"
    path.write_text("\ufeff\n" + json.dumps(row) + "\n\n", encoding="utf-8")
    assert load_dataset(path)[0].id == row["id"]
    with pytest.raises(DatasetError, match="cannot read"):
        load_dataset(tmp_path / "absent.jsonl")
    path.write_bytes(b"\xff\xfe")
    with pytest.raises(DatasetError, match="cannot read"):
        load_dataset(path)


@pytest.mark.parametrize("output,expected,passed", [
    ('{"action":"defer","reason":"extra"}', {"action": "defer"}, True),
    ('{"action":"DEFER"}', {"action": "defer"}, False),
    ('{"owner":null}', {"owner": None}, True),
    ('{}', {"owner": None}, False),
    ('{"ok":1}', {"ok": True}, False),
    ('{"n":true}', {"n": 1}, False),
    ('{"n":1.0}', {"n": 1}, True),
    ('{"x":{"a":1,"b":2}}', {"x": {"a": 1}}, False),
    ('{"x":{"a":false}}', {"x": {"a": 0}}, False),
    ('{"x":[true]}', {"x": [1]}, False),
    ('{"x":[1,2]}', {"x": [1, 2]}, True),
    ('{"x":[2,1]}', {"x": [1, 2]}, False),
    ('{"x":[]}', {"x": []}, True),
    ('{"x":{}}', {"x": []}, False),
    ('[]', {"action": "defer"}, False),
    ('```json\n{"x":1}\n```', {"x": 1}, False),
    ('{"x":1,"x":2}', {"x": 2}, False),
    ('{"x":NaN}', {"x": 1}, False),
    ('{"x":1e999}', {"x": 1}, False),
])
def test_exact_subset_json_decision_grading(output, expected, passed):
    assert grade_json(output, expected).passed is passed


def test_arm_defaults_are_identical_and_config_can_vary_them(tmp_path):
    arms = load_arms("a,b", default_model="fixture-model")
    assert arms[0].model == arms[1].model == "fixture-model"
    assert arms[0].system_prompt == arms[1].system_prompt
    config = tmp_path / "arms.json"
    config.write_text(json.dumps({"a": {}, "b": {"system_prompt": "Different prompt"}}), encoding="utf-8")
    configured = load_arms("a,b", config, "fixture-model")
    assert configured[0].system_prompt != configured[1].system_prompt
    assert configured[1].model == "fixture-model"


@pytest.mark.parametrize("names,raw,model", [
    ("a,a", None, "m"), ("a,", None, "m"), ("a", None, None),
    ("a", [], "m"), ("b", {"a": {}}, "m"),
    ("a", {"a": {"command": "echo unsafe"}}, "m"),
    ("a", {"a": {"system_prompt": ""}}, "m"),
    ("a", {"a": {"model": 2}}, "m"),
])
def test_arm_config_errors(tmp_path, names, raw, model):
    config = None
    if raw is not None:
        config = tmp_path / "arms.json"
        config.write_text(json.dumps(raw), encoding="utf-8")
    with pytest.raises(ValueError):
        load_arms(names, config, model)


def test_injected_adapter_request_does_not_send_expectations(row):
    observed = []

    def call(url, payload, headers, timeout):
        observed.append((url, payload, headers, timeout))
        return envelope('{"action":"defer","owner":null}')

    settings = OpenAISettings("https://pool.invalid/v1/", "fixture-token", 7)
    result = ResponsesAdapter(settings, call).complete(Case(**row), "fixture-model", "system")
    url, payload, headers, timeout = observed[0]
    assert url == "https://pool.invalid/v1/responses"
    assert payload == {"model": "fixture-model", "instructions": "system",
                       "input": [{"role": "user", "content": row["prompt"]}],
                       "stream": False, "store": False}
    assert headers["Authorization"] == "Bearer fixture-token"
    assert timeout == 7
    assert result.text == '{"action":"defer","owner":null}'
    assert result.response_id == "fixture-response"


@pytest.mark.parametrize("base,key,timeout", [
    ("", "key", 1), ("file:///tmp/pool", "key", 1),
    ("https://user:pass@pool.invalid", "key", 1),
    ("https://pool.invalid?token=x", "key", 1),
    ("https://pool.invalid/#fragment", "key", 1),
    ("https://pool.invalid", "", 1), ("https://pool.invalid", "key\n", 1),
    ("https://pool.invalid", "key", 0), ("https://pool.invalid", "key", float("nan")),
])
def test_explicit_endpoint_settings_validation(base, key, timeout):
    with pytest.raises(ValueError):
        OpenAISettings(base, key, timeout)


@pytest.mark.parametrize("response", [
    {"error": {"message": "failed"}}, {"status": "incomplete", "output": []},
    {"status": "failed", "output": []}, {}, {"output": []},
    {"output": [{"type": "message", "content": "bad"}]},
    {"output": [{"type": "message", "content": [{"type": "output_text", "text": 1}]}]},
])
def test_protocol_failures_are_not_successes(response):
    with pytest.raises(InferenceError):
        parse_completion(response)


def test_model_refusal_is_a_failed_decision_not_an_infra_exclusion():
    completion = parse_completion({"output": [{"type": "message", "content": [
        {"type": "refusal", "refusal": "Cannot comply"}]}]})
    assert not grade_json(completion.text, {"action": "defer"}).passed


def test_runner_records_all_cells_and_counts_errors_in_total(tmp_path, row):
    dataset = write_rows(tmp_path / "dataset.jsonl", [row])
    calls = iter([envelope('{"action":"defer","owner":null}'),
                  envelope('{"action":"wrong","owner":null}'),
                  InferenceError("secret must not appear"), envelope("not JSON")])

    def call(*args):
        result = next(calls)
        if isinstance(result, Exception):
            raise result
        return result

    adapter = ResponsesAdapter(OpenAISettings("https://pool.invalid/responses", "secret"), call)
    output = tmp_path / "run"
    summary = run_evaluation(load_dataset(dataset), load_arms("a,b", default_model="fixture"),
                             adapter, output, dataset, reps=2)
    records = [json.loads(line) for line in (output / "cases.jsonl").read_text().splitlines()]
    assert [record["status"] for record in records] == ["pass", "fail", "error", "fail"]
    assert summary["counts"] == {"total": 4, "passed": 1, "failed": 2, "errors": 1}
    assert summary["planned"] == len(records) == 4
    assert summary["by_arm"]["a"] == {"total": 2, "passed": 1, "failed": 0, "errors": 1}
    assert summary["mode"] == "smoke-identical-settings"
    assert json.loads((output / "summary.json").read_text()) == summary
    assert len(summary["dataset_sha256"]) == 64
    for artifact in output.iterdir():
        assert "secret" not in artifact.read_text()
    with pytest.raises(FileExistsError):
        run_evaluation(load_dataset(dataset), load_arms("a", default_model="fixture"),
                       adapter, output, dataset)


def test_cli_injected_transport_and_environment(tmp_path, monkeypatch, row, capsys):
    write_rows(tmp_path / "datasets/kanban-v1.jsonl", [row])
    monkeypatch.setenv("OPENAI_BASE_URL", "https://pool.invalid/v1")
    monkeypatch.setenv("OPENAI_API_KEY", "fixture-token")
    monkeypatch.setenv("OPENAI_MODEL", "fixture-model")
    calls = []

    def call(*args):
        calls.append(args)
        return envelope('{"action":"defer","owner":null}')

    rc = main(["--dataset", "kanban-v1", "--dataset-dir", str(tmp_path / "datasets"),
               "--arms", "a,b", "--output-dir", str(tmp_path / "run")], call=call)
    assert rc == 0
    assert len(calls) == 2
    report = json.loads(capsys.readouterr().out)
    assert report["counts"]["passed"] == report["planned"] == 2
    assert report["mode"] == "smoke-identical-settings"


@pytest.mark.parametrize("text,expected_rc", [('{}', 1), (None, 2)])
def test_cli_failure_exit_statuses(tmp_path, row, text, expected_rc):
    dataset = write_rows(tmp_path / "dataset.jsonl", [row])

    def call(*args):
        if text is None:
            raise TimeoutError("fixture only")
        return envelope(text)

    rc = main(["--dataset", str(dataset), "--arms", "a", "--model", "fixture",
               "--base-url", "https://pool.invalid", "--api-key", "fixture",
               "--output-dir", str(tmp_path / "run")], call=call)
    assert rc == expected_rc
    assert json.loads((tmp_path / "run/summary.json").read_text())["counts"]["total"] == 1


@pytest.mark.parametrize("extra", [[], ["--reps", "0"], ["--timeout", "nan"],
                                   ["--arms", "a,a"], ["--unknown-option"]])
def test_cli_errors_before_transport(tmp_path, monkeypatch, row, extra):
    dataset = write_rows(tmp_path / "dataset.jsonl", [row])
    for key in ("OPENAI_BASE_URL", "OPENAI_API_KEY", "OPENAI_MODEL"):
        monkeypatch.delenv(key, raising=False)
    called = []
    args = ["--dataset", str(dataset), "--model", "fixture"]
    if extra:
        args += ["--base-url", "https://pool.invalid", "--api-key", "fixture"]
    with pytest.raises(SystemExit) as exc:
        main([*args, *extra], call=lambda *args: called.append(args))
    assert exc.value.code == 2
    assert not called


def test_module_entry_point_exposes_help(monkeypatch, capsys):
    monkeypatch.setattr("sys.argv", ["python -m evals._harness", "--help"])
    with pytest.raises(SystemExit) as exc:
        runpy.run_module("evals._harness", run_name="__main__")
    assert exc.value.code == 0
    assert "--dataset-dir" in capsys.readouterr().out


@pytest.fixture
def http_pool():
    requests = []

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            requests.append((self.path, self.headers.get("Authorization"), body))
            if self.path.startswith("/redirect"):
                self.send_response(302)
                self.send_header("Location", "/should-not-be-called")
                data = b""
            elif self.path.startswith("/unavailable"):
                self.send_response(503)
                data = b"fixture error body"
            else:
                self.send_response(200)
                data = json.dumps(envelope('{"action":"defer","owner":null}')).encode()
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(data)

        def log_message(self, format, *args):
            return

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}", requests
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=10)
        assert not thread.is_alive()


def test_real_stdlib_http_adapter_success_no_redirect_or_fallback(http_pool, row):
    base, requests = http_pool
    adapter = ResponsesAdapter(OpenAISettings(base + "/v1", "fixture-token"))
    assert grade_json(adapter.complete(Case(**row), "fixture", "system").text, row["expected"]).passed
    assert requests[0][0:2] == ("/v1/responses", "Bearer fixture-token")
    for path in ("/redirect", "/unavailable"):
        with pytest.raises(InferenceError, match="Responses HTTP"):
            ResponsesAdapter(OpenAISettings(base + path, "fixture-token")).complete(
                Case(**row), "fixture", "system")
    assert [request[0] for request in requests] == [
        "/v1/responses", "/redirect/responses", "/unavailable/responses"]


@pytest.mark.parametrize("endpoint,exit_code,status", [
    ("/v1", 0, "pass"), ("/unavailable", 2, "error"),
])
def test_cli_real_http_path_records_results(tmp_path, http_pool, row, endpoint, exit_code, status):
    base, requests = http_pool
    dataset = write_rows(tmp_path / "datasets/kanban-v1.jsonl", [row])
    output = tmp_path / "run"
    rc = main(["--dataset", "kanban-v1", "--dataset-dir", str(dataset.parent),
               "--arms", "a,b", "--model", "fixture-model", "--base-url", base + endpoint,
               "--api-key", "fixture-token", "--output-dir", str(output)])
    assert rc == exit_code
    records = [json.loads(line) for line in (output / "cases.jsonl").read_text().splitlines()]
    assert [record["status"] for record in records] == [status, status]
    assert len(requests) == 2  # no retries, even on 503
    assert json.loads((output / "summary.json").read_text())["counts"]["total"] == 2
