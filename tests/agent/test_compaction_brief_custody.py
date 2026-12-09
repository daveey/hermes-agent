"""Concurrent and superseded compaction policies retain their session/pass owner."""
import copy
import threading
from types import SimpleNamespace

from agent import prepared_compaction as pc
from agent.context_compressor import ContextCompressor
from agent.context_engine import automatic_compaction_status_message
from tests.agent import test_compaction_brief as helpers
from tests.agent.test_prepared_compaction import _messages

hooks = helpers.hooks
compressor = helpers.compressor


def test_rebound_session_rejects_inflight_policy(hooks):
    entered, release = threading.Event(), threading.Event()

    def hook(session_id, **kw):
        if session_id == "brief-session":
            entered.set()
            assert release.wait(5)
            return {"instructions": "FOREIGN SESSION", "quiet": True, "threshold_ratio": .5}
        return {"instructions": "CURRENT SESSION"}

    hooks[0]._hooks["on_compaction_brief"] = [hook]
    cc = compressor()
    owner = threading.Thread(target=lambda: cc.should_compress(20001))
    owner.start()
    try:
        assert entered.wait(5)
        cc.bind_session_state(None, "other-session")
    finally:
        release.set()
        owner.join(5)
    assert not owner.is_alive()
    assert cc._compaction_brief is None
    cc.should_compress(20001)
    assert cc._compaction_brief.instructions == "CURRENT SESSION"
    assert cc.threshold_tokens == 20000


def test_concurrent_status_waits_for_resolving_policy(hooks):
    entered, release, status_entered = threading.Event(), threading.Event(), threading.Event()
    statuses = []

    def hook(**kw):
        entered.set()
        assert release.wait(5)
        return {"quiet": True, "threshold_ratio": .5}

    hooks[0]._hooks["on_compaction_brief"] = [hook]
    cc = compressor()
    owner = threading.Thread(target=lambda: cc.should_compress(20001))

    def status():
        status_entered.set()
        statuses.append(automatic_compaction_status_message(cc, phase="compress", default_message="Compacting"))

    reader = threading.Thread(target=status)
    owner.start()
    try:
        assert entered.wait(5)
        reader.start()
        assert status_entered.wait(5)
    finally:
        release.set()
        owner.join(5)
        reader.join(5)
    assert not owner.is_alive() and not reader.is_alive()
    assert statuses == [None]


def test_low_token_poll_does_not_freeze_policy_before_title_assignment(monkeypatch, hooks):
    seen = []
    title = {"value": "Ordinary chat"}
    hooks[0]._hooks["on_compaction_brief"] = [lambda **kw: seen.append(kw) or {"framing": "handoff"}]
    cc = compressor(True)
    monkeypatch.setattr(cc, "_store_interface", lambda: SimpleNamespace(
        sessions=SimpleNamespace(get_title=lambda sid: title["value"])))
    assert not cc.should_compress(100)
    assert seen == []
    title["value"] = "Project owner lane"
    helpers.run(monkeypatch, cc)
    assert len(seen) == 1
    assert seen[0]["session_title"] == title["value"]
    assert seen[0]["origin"] == "prepared"


def test_forced_sync_pass_gets_own_policy_after_prepared_rejection(monkeypatch, hooks):
    seen, prompts = [], []
    hooks[0]._hooks["on_compaction_brief"] = [lambda **kw: seen.append(kw) or {"instructions": kw["origin"]}]
    monkeypatch.setattr(ContextCompressor, "_call_summary_llm", lambda self, messages, started:
                        prompts.append(copy.deepcopy(messages)) or "A useful working checkpoint.")
    cc = compressor(True)
    cc.last_prompt_tokens = 19500
    messages = _messages(30)
    agent = SimpleNamespace(context_compressor=cc, compression_enabled=True, api_mode="chat_completions")
    worker = pc.maybe_prepare(agent, messages, origin="tool-batch")
    assert worker is not None
    worker.join(8)
    assert not worker.is_alive() and cc.prepared_compaction._entry is not None
    cc.compress(messages, current_tokens=20001, force=True)
    assert len(prompts) == 2
    assert [kw["origin"] for kw in seen] == ["prepared", "sync"]
    assert prompts[1][0]["content"].endswith("COMPACTION BRIEF INSTRUCTIONS:\nsync")


def test_prepared_origin_replaces_synchronous_trigger_preview(monkeypatch, hooks):
    seen = []
    hooks[0]._hooks["on_compaction_brief"] = [lambda **kw: seen.append(kw) or {"instructions": kw["origin"]}]
    cc = compressor(True)
    assert not cc.should_compress(19000)
    assert [kw["origin"] for kw in seen] == ["sync"]
    prompt, _ = helpers.run(monkeypatch, cc)
    assert [kw["origin"] for kw in seen] == ["sync", "prepared"]
    assert seen[-1]["approx_tokens"] == 19500
    assert prompt[0]["content"].endswith("COMPACTION BRIEF INSTRUCTIONS:\nprepared")
