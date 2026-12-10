"""Dependency-free, POSIX batch runner for a trusted disposable container.

Run this file directly, not through the Hermes package. See
website/docs/developer-guide/stdlib-runner.md for the session contract.
This executes arbitrary model-selected bash; it is NOT a security sandbox.
"""

import argparse
import codecs
from dataclasses import dataclass
import http.client
import json
import math
import os
from pathlib import Path
import signal
import subprocess
import sys
import time
import urllib.request


def finite_nonnegative(value):
    """Keep all numeric inputs and accumulated cost JSON-safe and representable."""
    if isinstance(value, bool) or not isinstance(value, (float, int)):
        raise ValueError("expected a finite nonnegative number")
    try:
        number = float(value)
    except OverflowError:
        raise ValueError("number exceeds the supported finite range") from None
    if not math.isfinite(number) or number < 0:
        raise ValueError("expected a finite nonnegative number")
    return number


@dataclass(frozen=True)
class Config:
    base_url: str
    model: str
    api_key_env: str = "OPENAI_API_KEY"
    api_mode: str = "chat_completions"
    max_output_tokens: int = 4096
    max_turns: int = 50
    max_cost_usd: float = 10.0
    bash_timeout_seconds: float = 60.0
    request_timeout_seconds: float = 120.0
    tool_output_max_chars: int = 20000
    input_cost_per_million: float = 0.0
    output_cost_per_million: float = 0.0

    @classmethod
    def load(cls, path):
        config = cls(**json.loads(path.read_text(encoding="utf-8-sig")))
        for name in ("max_turns", "tool_output_max_chars", "max_output_tokens"):
            value = getattr(config, name)
            if type(value) is not int or value < 0:
                raise ValueError(f"{name} must be a nonnegative integer")
        for name in ("max_cost_usd", "bash_timeout_seconds", "request_timeout_seconds",
                     "input_cost_per_million", "output_cost_per_million"):
            finite_nonnegative(getattr(config, name))
        if config.bash_timeout_seconds == 0 or config.request_timeout_seconds == 0:
            raise ValueError("timeouts must be positive")
        for name in ("base_url", "model", "api_key_env"):
            if not isinstance(getattr(config, name), str) or not getattr(config, name):
                raise ValueError(f"{name} must be a nonempty string")
        if not config.base_url.startswith(("https://", "http://")):
            raise ValueError("base_url must be an HTTP(S) API root")
        if config.api_mode not in API_MODES:
            raise ValueError("unsupported api_mode")
        if config.max_output_tokens == 0:
            raise ValueError("max_output_tokens must be positive")
        return config


BASH_TOOL = {
    "type": "function",
    "function": {
        "name": "bash",
        "description": "Run a bash command in the session directory (no persistent shell).",
        "parameters": {
            "type": "object",
            "properties": {
                "command": {"type": "string"},
                "timeout_s": {"type": "number", "exclusiveMinimum": 0,
                              "description": "Timeout in seconds, capped by session configuration."},
                "description": {"type": "string", "description": "Short purpose of the command."},
            },
            "required": ["command"],
            "additionalProperties": False,
        },
    },
}


def append_event(log, event):
    with (log / "journal.jsonl").open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(event, ensure_ascii=False, allow_nan=False) + "\n")


def output_preview(path, limit):
    """Keep a bounded character head/tail without loading the spill into memory."""
    head, tail, total = "", "", 0
    decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
    with path.open("rb") as handle:
        while True:
            block = handle.read(65536)
            text = decoder.decode(block, final=not block)
            total += len(text)
            head = (head + text)[:limit]
            tail = (tail + text)[-limit:] if limit else ""
            if not block:
                break
    if total <= limit:
        return head, False
    marker = "\n... [middle truncated; full output in spill file] ...\n"
    marker = marker[:limit]
    remaining = limit - len(marker)
    left = (remaining + 1) // 2
    right = remaining // 2
    return head[:left] + marker + (tail[-right:] if right else ""), True


def kill_group(pid):
    try:
        os.killpg(pid, signal.SIGKILL)  # windows-footgun: ok -- POSIX-only runner, fenced in main
    except ProcessLookupError:
        # The shell and all descendants already exited.
        return


def execute_bash(command, session, spill, config, timeout_s=None):
    timed_out = False
    started = time.monotonic()
    # Regular files avoid both unbounded communicate() buffers and inherited-pipe
    # hangs when descendants outlive the shell. Raw bytes are preserved verbatim.
    with spill.open("wb") as output:
        process = subprocess.Popen(
            ["bash", "-c", command], cwd=session, stdin=subprocess.DEVNULL,
            # detached-spawn: ok -- waited with timeout and group SIGKILL in finally
            stdout=output, stderr=subprocess.STDOUT, start_new_session=True,
        )
        try:
            process.wait(timeout=timeout_s if timeout_s is not None else config.bash_timeout_seconds)
        except subprocess.TimeoutExpired:
            timed_out = True
        finally:
            kill_group(process.pid)
            process.wait()  # health: allow HX006 -- reap after group SIGKILL; output is a regular file, not a pipe
    preview, truncated = output_preview(spill, config.tool_output_max_chars)
    return {
        "output": preview, "exit_code": process.returncode,
        "timed_out": timed_out, "truncated": truncated,
        "output_file": str(spill.relative_to(session)),
        "elapsed_seconds": time.monotonic() - started,
    }


class NoRedirect(urllib.request.HTTPRedirectHandler):
    """Credentials are authorized only for the configured endpoint, never redirects."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def chat_payload(config, messages):
    return {"model": config.model, "messages": messages, "tools": [BASH_TOOL],
            "stream": False}


def responses_payload(config, messages):
    items = []
    for message in messages[1:]:
        if message["role"] == "assistant":
            # Replay all output items, including reasoning/encrypted state and IDs.
            items.extend(message["provider_output"])
        elif message["role"] == "tool":
            items.append({"type": "function_call_output", "call_id": message["tool_call_id"],
                          "output": message["content"]})
        else:
            items.append(message)
    return {"model": config.model, "instructions": messages[0]["content"],
            "input": items, "tools": [{"type": "function", **BASH_TOOL["function"],
                                       "strict": False}],
            "max_output_tokens": config.max_output_tokens, "store": False, "stream": False,
            "include": ["reasoning.encrypted_content"]}


def anthropic_payload(config, messages):
    history = []
    for message in messages[1:]:
        if message["role"] == "tool":
            block = {"type": "tool_result", "tool_use_id": message["tool_call_id"],
                     "content": message["content"]}
            if history and history[-1]["role"] == "user":
                history[-1]["content"].append(block)
            else:
                history.append({"role": "user", "content": [block]})
        elif message["role"] == "assistant":
            history.append({"role": "assistant", "content": message["provider_output"]})
        else:
            history.append(message)
    tool = BASH_TOOL["function"]
    return {"model": config.model, "system": messages[0]["content"], "messages": history,
            "tools": [{"name": tool["name"], "description": tool["description"],
                       "input_schema": tool["parameters"]}],
            "max_tokens": config.max_output_tokens, "stream": False}


def normalize_blocks(response, mode):
    """Adapt native provider output to the small loop's common message shape."""
    if not isinstance(response, dict):
        raise ValueError("provider response must be an object")
    if response.get("error"):
        raise ValueError("provider reported an error")
    if mode == "responses":
        if response.get("status") != "completed":
            raise ValueError("response did not complete")
        blocks = response["output"]
    else:
        if response.get("stop_reason") not in ("end_turn", "tool_use", "stop_sequence"):
            raise ValueError("message did not complete")
        blocks = response["content"]
    if not isinstance(blocks, list):
        raise ValueError("provider output must be an array")
    text, calls = [], []
    for block in blocks:
        if not isinstance(block, dict):
            raise ValueError("provider output items must be objects")
        kind = block["type"]
        if kind == "message":
            for part in block["content"]:
                if part["type"] == "output_text":
                    text.append(part["text"])
                elif part["type"] == "refusal":
                    text.append(part["refusal"])
        elif kind == "text":
            text.append(block["text"])
        elif kind in ("function_call", "tool_use"):
            identifier = block["call_id"] if kind == "function_call" else block["id"]
            arguments = block["arguments"] if kind == "function_call" else json.dumps(block["input"])
            calls.append({"id": identifier, "type": "function", "function": {
                "name": block["name"], "arguments": arguments}})
    usage = response.get("usage") or {}
    if not isinstance(usage, dict):
        raise ValueError("usage must be an object")
    usage = dict(usage)
    usage["prompt_tokens"] = usage.get("input_tokens", 0)
    usage["completion_tokens"] = usage.get("output_tokens", 0)
    if mode == "anthropic_messages":
        # Anthropic reports cached input separately; use the configured input
        # rate for all input tokens (conservative when cache-read rates are lower).
        usage["prompt_tokens"] = sum(finite_nonnegative(usage.get(key, 0)) for key in (
            "input_tokens", "cache_creation_input_tokens", "cache_read_input_tokens"))
    message = {"role": "assistant", "content": "".join(text), "tool_calls": calls,
               "provider_output": blocks}
    return {"choices": [{"message": message}], "usage": usage}


API_MODES = {
    "chat_completions": ("/chat/completions", chat_payload),
    "responses": ("/responses", responses_payload),
    "anthropic_messages": ("/messages", anthropic_payload),
}


def completion(config, messages):
    endpoint, build_payload = API_MODES[config.api_mode]
    payload = build_payload(config, messages)
    headers = {"Content-Type": "application/json"}
    key = os.environ.get(config.api_key_env)
    if config.api_mode == "anthropic_messages":
        headers["anthropic-version"] = "2023-06-01"
        if key:
            headers["x-api-key"] = key
    elif key:
        headers["Authorization"] = "Bearer " + key
    request = urllib.request.Request(
        config.base_url.rstrip("/") + endpoint,
        data=json.dumps(payload).encode("utf-8"), headers=headers, method="POST",
    )
    opener = urllib.request.build_opener(NoRedirect())
    with opener.open(request, timeout=config.request_timeout_seconds) as response:
        body = json.load(response)
    if config.api_mode == "chat_completions":
        return body
    return normalize_blocks(body, config.api_mode)


def validate_response(response):
    """Reject malformed wire containers before they enter the journal/result."""
    if not isinstance(response, dict):
        raise ValueError("provider response must be an object")
    choices = response.get("choices")
    if not isinstance(choices, list) or not choices or not isinstance(choices[0], dict):
        raise ValueError("provider response requires a choice")
    message = choices[0].get("message")
    if not isinstance(message, dict):
        raise ValueError("provider message must be an object")
    content = message.get("content")
    if content is not None and not isinstance(content, str):
        raise ValueError("provider content must be string or null")
    calls = message.get("tool_calls", [])
    if calls is None:
        calls = []
    if not isinstance(calls, list):
        raise ValueError("tool_calls must be an array")
    for call in calls:
        if not isinstance(call, dict) or not isinstance(call.get("id"), str) or not call["id"]:
            raise ValueError("tool calls require a nonempty string id")
    usage = response.get("usage")
    if usage is not None and not isinstance(usage, dict):
        raise ValueError("usage must be an object")
    return message, calls


def response_cost(response, config):
    usage = response.get("usage") or {}
    # Some compatible providers supply the actual billed cost. Otherwise use
    # explicitly configured rates; zero rates mean unpriced, not free inference.
    cost = usage.get("cost")
    if cost is None:
        prompt = finite_nonnegative(usage.get("prompt_tokens", 0))
        completion_tokens = finite_nonnegative(usage.get("completion_tokens", 0))
        cost = (prompt * config.input_cost_per_million
                + completion_tokens * config.output_cost_per_million) / 1e6
    return finite_nonnegative(cost)


def tool_result(call, turn, index, session, log, config):
    try:
        function = call["function"]
        if function["name"] != "bash":
            raise ValueError("only the bash tool is supported")
        arguments = json.loads(function["arguments"])
        if not isinstance(arguments, dict) or "command" not in arguments or set(arguments) - {
                "command", "timeout_s", "description"}:
            raise ValueError("bash requires command and optional timeout_s/description")
        if not isinstance(arguments["command"], str):
            raise ValueError("command must be a string")
        if "description" in arguments and not isinstance(arguments["description"], str):
            raise ValueError("description must be a string")
        timeout_s = finite_nonnegative(arguments.get("timeout_s", config.bash_timeout_seconds))
        if timeout_s == 0:
            raise ValueError("timeout_s must be positive")
        timeout_s = min(timeout_s, config.bash_timeout_seconds)
        spill = log / "outputs" / f"turn-{turn:04d}-tool-{index:04d}.txt"
        result = execute_bash(arguments["command"], session, spill, config, timeout_s)
    except (KeyError, TypeError, ValueError) as exc:
        result = {"error": str(exc)}
    append_event(log, {"event": "tool", "turn": turn, "tool_call_id": call["id"], **result})
    return {"role": "tool", "tool_call_id": call["id"], "content": json.dumps(result)}


def meter(log, turn, cost, started):
    elapsed = time.monotonic() - started
    line = f"meter turn={turn} cost_usd={cost:.6f} elapsed_seconds={elapsed:.3f}"
    print(line, flush=True)
    with (log / "turns.md").open("a", encoding="utf-8") as handle:
        handle.write(line + "\n")
    append_event(log, {"event": "meter", "turn": turn, "cost_usd": cost,
                       "elapsed_seconds": elapsed})


def run(session):
    session = session.resolve()
    log = session / "log"
    log.mkdir(exist_ok=True)
    # Never append a new invocation to a prior run's journal/result silently.
    with (log / "journal.jsonl").open("x", encoding="utf-8"):
        pass
    started, cost, turns = time.monotonic(), 0.0, 0
    result, reason, status = "", "max_turns", 0
    try:
        config = Config.load(session / "config.json")
        messages = [
            {"role": "system", "content": (session / "prompt.md").read_text(encoding="utf-8-sig")},
            {"role": "user", "content": (session / "task.md").read_text(encoding="utf-8-sig")},
        ]
        (log / "outputs").mkdir(exist_ok=True)
        append_event(log, {"event": "start", "model": config.model})
        while turns < config.max_turns:
            if cost >= config.max_cost_usd:
                reason = "max_cost_usd"
                break
            turns += 1
            try:
                response = completion(config, messages)
                message, calls = validate_response(response)
                # Validate before assignment: an overflowing turn must not poison
                # the meter or final stop event with non-serializable infinity.
                cost = finite_nonnegative(cost + response_cost(response, config))
                assistant = {"role": "assistant", "content": message.get("content")}
                if calls:
                    assistant["tool_calls"] = calls
                if "provider_output" in message:
                    assistant["provider_output"] = message["provider_output"]
                messages.append(assistant)
                append_event(log, {"event": "assistant", "turn": turns, "message": assistant,
                                   "usage": response.get("usage", {})})
                result = message.get("content") or ""
                if not calls:
                    reason = "completed"
                    break
                if cost >= config.max_cost_usd:
                    reason = "max_cost_usd"
                    break
                for index, call in enumerate(calls, 1):
                    messages.append(tool_result(call, turns, index, session, log, config))
            finally:
                meter(log, turns, cost, started)
    except (OSError, ValueError, TypeError, KeyError, IndexError, OverflowError,
            http.client.HTTPException) as exc:
        # Do not journal exception text from HTTP errors (may contain credentials).
        reason, status = "error", 1
        result = f"Runner failed ({type(exc).__name__}). Check session inputs and provider availability."
        append_event(log, {"event": "error", "type": type(exc).__name__})
    finally:
        if reason != "completed":
            result = (result + f"\n\nStopped: {reason}.").lstrip()
        (log / "result.md").write_text(result + "\n", encoding="utf-8")
        append_event(log, {"event": "stop", "reason": reason, "turns": turns, "cost_usd": cost})
    return status


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--session-dir", required=True, type=Path)
    args = parser.parse_args()
    if os.name != "posix":
        parser.error("the standalone bash runner requires POSIX process groups")
    try:
        return run(args.session_dir)
    except OSError as exc:
        print(f"Cannot open a fresh session log ({type(exc).__name__}).", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
