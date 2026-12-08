"""Regression tests for multi-turn prompt-cache prefix stability ("system" + "tools").

Guards against regressions that silently invalidate Anthropic / OpenAI-wire prompt
caches across multi-turn conversations or session resumes:
  1. ``system`` content (modulo ``cache_control`` markers) must remain byte-for-byte
     identical across turns, even when git HEAD advances, ``AGENTS.md`` mutates on
     disk, or wall-clock time advances between turns.
  2. ``tools`` definitions (modulo ``cache_control`` markers) must remain byte-for-byte
     identical in both content and order across turns and fresh-agent resumes.
  3. ``AGENTS.md`` content must appear at most once in ``system`` (never duplicated).
  4. Dynamic git commit SHAs produced after Turn 1 and sub-day ``HH:MM:SS`` wall-clock
     timestamps must never leak into ``system``.
"""

from __future__ import annotations

import datetime as dt
import os
import re
import subprocess
from pathlib import Path
from typing import Any

import pytest

from tests.e2e.core.history._helpers import NO_BACKGROUND_REVIEW, OFFLINE_CONFIG, canon
from tests.fakes.fake_llm_provider import FakeLLMServer, Text, ToolCall, write_hermes_home

AGENTS_SENTINEL = "CACHE_STABILITY_SENTINEL_AGENTS_V1_9f2a4c"
AGENTS_MUTATED_SENTINEL = "CACHE_STABILITY_MUTATED_AGENTS_V2_7e1b8d"


def _strip_cache_control(value: Any) -> Any:
    """Normalize payload for prefix comparison: drop cache_control, fold lone text blocks."""
    if isinstance(value, list):
        items = [_strip_cache_control(v) for v in value]
        if len(items) == 1 and isinstance(items[0], dict) and set(items[0]) == {"type", "text"}:
            return items[0]["text"]
        return items
    if isinstance(value, dict):
        return {k: _strip_cache_control(v) for k, v in value.items() if k != "cache_control"}
    return value


def _extract_system_and_tools(request: dict[str, Any]) -> tuple[Any, Any, str]:
    """Return (normalized_system, normalized_tools, system_text) for an OpenAI-wire request."""
    messages = request.get("messages") or []
    assert messages and messages[0].get("role") == "system", (
        f"Expected leading system message in request, got roles={[m.get('role') for m in messages[:3]]}"
    )
    norm_system = _strip_cache_control(messages[0].get("content"))
    norm_tools = _strip_cache_control(request.get("tools") or [])
    if isinstance(norm_system, str):
        sys_text = norm_system
    elif isinstance(norm_system, list):
        sys_text = "\n".join(
            part.get("text", "") for part in norm_system if isinstance(part, dict)
        )
    else:
        sys_text = str(norm_system)
    return norm_system, norm_tools, sys_text


def _git(cwd: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", "-C", str(cwd), *args],
        check=True,
        capture_output=True,
        text=True,
    )
    return proc.stdout.strip()


def _init_git_workspace(tmp_path: Path) -> tuple[Path, str]:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.email", "test@example.com")
    _git(repo, "config", "user.name", "Test User")
    (repo / "AGENTS.md").write_text(
        f"# Repo Guidelines\n\nAlways preserve {AGENTS_SENTINEL}.\n",
        encoding="utf-8",
    )
    (repo / "README.md").write_text("v1\n", encoding="utf-8")
    _git(repo, "add", "AGENTS.md", "README.md")
    _git(repo, "commit", "-m", "initial commit")
    sha1 = _git(repo, "rev-parse", "HEAD")
    return repo, sha1


@pytest.fixture
def caching_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    home = Path(os.environ["HERMES_HOME"])
    repo, sha1 = _init_git_workspace(tmp_path)
    monkeypatch.setenv("TERMINAL_CWD", str(repo))
    monkeypatch.chdir(repo)

    srv = FakeLLMServer([]).__enter__()
    route = (
        f"custom_providers:\n"
        f"  - name: cacherelay\n"
        f"    base_url: {srv.base_url}\n"
        f"    api_key: sk-fake-e2e\n"
        f"    models:\n"
        f"      fake-model:\n"
        f"        prompt_caching: true\n"
    )
    write_hermes_home(
        home,
        srv.base_url,
        extra_config=OFFLINE_CONFIG + NO_BACKGROUND_REVIEW + route,
    )
    yield srv, home, repo, sha1
    srv.__exit__(None, None, None)


def _make_agent(srv: FakeLLMServer, home: Path, session_id: str = "cache-stability-session"):
    from persistence_assembly import open_persistence, profile_scope
    from run_agent import AIAgent

    agent = AIAgent(
        provider="custom:cacherelay",
        base_url=srv.base_url,
        api_key="sk-fake-e2e",
        model="fake-model",
        persistence=open_persistence(profile_scope(home=home)),
        session_id=session_id,
        quiet_mode=True,
        platform="cli",
    )
    assert agent._use_prompt_caching is True
    return agent


def test_multiturn_system_and_tools_byte_stable_across_git_time_and_resume(
    caching_env,
    monkeypatch: pytest.MonkeyPatch,
):
    """System prompt and tools[] stay byte-for-byte identical across turns and fresh-agent resumes
    even when git HEAD advances, AGENTS.md changes on disk, and wall-clock time moves forward."""
    import hermes_time

    srv, home, repo, _sha1 = caching_env
    fake_now = [dt.datetime(2026, 6, 15, 9, 12, 34, tzinfo=dt.UTC)]
    monkeypatch.setattr(hermes_time, "now", lambda: fake_now[0])

    # Turn 1 (with one tool call + final text), Turn 2 (same agent), Turn 3 (fresh resumed agent).
    srv.push(
        ToolCall("terminal", {"command": "echo step-one"}),
        Text("turn-1 complete"),
        Text("turn-2 complete"),
        ToolCall("terminal", {"command": "echo step-three"}),
        Text("turn-3 complete"),
    )

    agent1 = _make_agent(srv, home)
    history = agent1.run_conversation("start work", conversation_history=[], task_id="t1")["messages"]

    # Mutate dynamic environment between Turn 1 and Turn 2:
    # 1) Advance wall clock by 2h 17m 49s (same day).
    fake_now[0] = dt.datetime(2026, 6, 15, 11, 30, 23, tzinfo=dt.UTC)
    # 2) Mutate AGENTS.md and create a new git commit (new HEAD SHA).
    (repo / "AGENTS.md").write_text(
        f"# Repo Guidelines\n\nUpdated {AGENTS_MUTATED_SENTINEL}.\n",
        encoding="utf-8",
    )
    (repo / "README.md").write_text("v2\n", encoding="utf-8")
    _git(repo, "add", "AGENTS.md", "README.md")
    _git(repo, "commit", "-m", "advance HEAD between turns")
    sha2 = _git(repo, "rev-parse", "HEAD")

    # Turn 2 on the same agent instance.
    history = agent1.run_conversation("continue work", conversation_history=history, task_id="t2")["messages"]
    agent1.close()

    # Advance wall clock again before a fresh AIAgent resumes the same session_id from persistence.
    fake_now[0] = dt.datetime(2026, 6, 15, 14, 45, 59, tzinfo=dt.UTC)
    agent2 = _make_agent(srv, home)
    agent2.run_conversation("resume and finish", conversation_history=history, task_id="t3")
    agent2.close()

    requests = srv.main_requests()
    assert len(requests) == 5, f"Expected 5 LLM requests across 3 turns, got {len(requests)}"

    # Every request on a caching route must carry cache_control markers.
    for idx, req in enumerate(requests):
        assert "cache_control" in canon(req), f"Request {idx} missing cache_control markers"

    sys0, tools0, sys0_text = _extract_system_and_tools(requests[0])

    # 1. AGENTS.md loaded exactly once (never duplicated) and never swapped mid-session.
    assert sys0_text.count(AGENTS_SENTINEL) == 1, (
        f"Expected AGENTS.md sentinel exactly once in system prompt, found {sys0_text.count(AGENTS_SENTINEL)}"
    )
    assert AGENTS_MUTATED_SENTINEL not in sys0_text

    # 2. No dynamic git SHA or sub-day HH:MM:SS timestamp leaks into the system prompt.
    assert sha2 not in sys0_text and sha2[:8] not in sys0_text
    assert not re.search(r"\b(?:09:12:34|11:30:23|14:45:59)\b", sys0_text), (
        "Sub-day HH:MM:SS wall-clock timestamp leaked into system prompt"
    )

    # 3. Byte-for-byte identity of normalized system prompt and tools[] across ALL requests.
    canon_sys0 = canon(sys0)
    canon_tools0 = canon(tools0)
    for idx, req in enumerate(requests[1:], start=1):
        sys_i, tools_i, sys_i_text = _extract_system_and_tools(req)
        assert canon(sys_i) == canon_sys0, (
            f"System prompt drifted on request {idx} (breaks Anthropic prompt cache prefix)"
        )
        assert canon(tools_i) == canon_tools0, (
            f"tools[] drifted on request {idx} (breaks Anthropic prompt cache prefix)"
        )
        assert sys_i_text.count(AGENTS_SENTINEL) == 1
        assert AGENTS_MUTATED_SENTINEL not in sys_i_text
        assert sha2 not in sys_i_text and sha2[:8] not in sys_i_text
