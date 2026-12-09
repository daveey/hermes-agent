"""Tests for subscription-fenced auxiliary class:* routing and compression feasibility."""
from __future__ import annotations

import asyncio
from copy import deepcopy
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import httpx
import pytest

from agent import auxiliary_client as aux
from agent.class_routing.auxiliary import DeferredClassClient, class_compression_context_window
from agent.class_routing.policy import ModelRoutingError


def _routing_config() -> dict:
    def route(provider: str, model: str, ctx: int, weight: int = 1) -> dict:
        return {
            "provider": provider,
            "model": model,
            "billing": "subscription",
            "weight": weight,
            "eligible": True,
            "funding_verified": True,
            "capabilities": {
                "tools": True,
                "vision": True,
                "json": True,
                "streaming": True,
                "context_tokens": ctx,
            },
        }

    return {
        "model": {"default": "claude-opus-5-5", "provider": "anthropic"},
        "auxiliary": {
            "compression": {"model": "class:fast", "provider": "auto"},
            "title_generation": {"model": "class:fast", "provider": "auto"},
        },
        "model_routing": {
            "enabled": True,
            "policy_version": 1,
            "allow_metered": False,
            "enforce_subscription_only": True,
            "routes": {
                "fast": [
                    route("anthropic", "claude-haiku-5-5", 1_000_000),
                    route("openai-codex", "gpt-6-luna", 272_000),
                ],
                "standard": [
                    route("anthropic", "claude-sonnet-5-5", 1_000_000),
                ],
                "deep": [
                    route("anthropic", "claude-opus-5-5", 1_000_000),
                ],
            },
        },
    }


@pytest.fixture
def isolated_aux_class_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    cfg = _routing_config()
    monkeypatch.setattr("hermes_cli.config_effective.load_user_config_effective", lambda: deepcopy(cfg))
    monkeypatch.setattr(
        aux,
        "_get_auxiliary_task_config",
        lambda task: deepcopy((cfg.get("auxiliary") or {}).get(task or "", {})),
    )

    from agent import credential_pool
    from hermes_cli import runtime_provider

    anth_token = "sk-ant-" + "oat-aux-test"
    codex_token = "codex-oauth-aux-test"
    pools = {}
    for provider, key in [("anthropic", anth_token), ("openai-codex", codex_token)]:
        entry = SimpleNamespace(id=f"{provider}-1", auth_type="oauth", access_token=key, runtime_api_key=key)
        pools[provider] = SimpleNamespace(
            has_available=Mock(return_value=True),
            select=Mock(return_value=entry),
            current=lambda e=entry: e,
            mark_exhausted_and_rotate=Mock(return_value=None),
        )

    def load(provider: str, *, allowed_auth_types=None):
        assert allowed_auth_types == {"oauth"}
        return pools[provider]

    monkeypatch.setattr(credential_pool, "load_pool", load)
    monkeypatch.setattr(runtime_provider, "_pool_entry_api_key", lambda entry: entry.runtime_api_key)
    monkeypatch.setattr(runtime_provider, "_raise_if_provider_disabled", lambda _prov: None)

    def resolve(*, provider, entry, model_cfg, pool, requested_provider, target_model):
        assert not target_model.startswith("class:")
        return {
            "provider": provider,
            "requested_provider": provider,
            "api_key": entry.runtime_api_key,
            "base_url": (
                "https://api.anthropic.com"
                if provider == "anthropic"
                else "https://chatgpt.com/backend-api/codex"
            ),
            "api_mode": "anthropic_messages" if provider == "anthropic" else "codex_responses",
            "credential_pool": pool,
        }

    monkeypatch.setattr(runtime_provider, "_resolve_runtime_from_pool_entry", resolve)

    wire_calls: list[tuple[str, dict, dict]] = []

    def anthropic_transport_handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        wire_calls.append((str(request.url), dict(request.headers), body))
        if body.get("stream"):
            sse = (
                'event: message_start\ndata: {"type":"message_start","message":{"id":"msg_1","type":"message","role":"assistant","model":"'
                + body["model"]
                + '","content":[],"usage":{"input_tokens":10,"output_tokens":1}}}\n\n'
                'event: content_block_start\ndata: {"type":"content_block_start","index":0,"content_block":{"type":"text","text":""}}\n\n'
                'event: content_block_delta\ndata: {"type":"content_block_delta","index":0,"delta":{"type":"text_delta","text":"summary ok"}}\n\n'
                'event: content_block_stop\ndata: {"type":"content_block_stop","index":0}\n\n'
                'event: message_delta\ndata: {"type":"message_delta","delta":{"stop_reason":"end_turn"},"usage":{"output_tokens":2}}\n\n'
                'event: message_stop\ndata: {"type":"message_stop"}\n\n'
            )
            return httpx.Response(200, headers={"content-type": "text/event-stream"}, text=sse, request=request)
        return httpx.Response(
            200,
            json={
                "id": "msg_1",
                "type": "message",
                "role": "assistant",
                "model": body["model"],
                "content": [{"type": "text", "text": "summary ok"}],
                "stop_reason": "end_turn",
                "usage": {"input_tokens": 10, "output_tokens": 2},
            },
            request=request,
        )

    from agent import anthropic_adapter

    orig_build = anthropic_adapter.build_anthropic_client

    def build_mocked_anthropic(api_key: str, base_url: str | None = None):
        cli = orig_build(api_key, base_url)
        cli._client._transport = httpx.MockTransport(anthropic_transport_handler)
        cli._client._mounts = {}
        return cli

    monkeypatch.setattr(anthropic_adapter, "build_anthropic_client", build_mocked_anthropic)
    return cfg, pools, wire_calls


@pytest.mark.parametrize("mode", ["sync", "async", "stream"])
def test_auxiliary_class_fast_resolves_concrete_subscription_route_on_wire(mode, isolated_aux_class_env):
    cfg, _pools, wire_calls = isolated_aux_class_env
    # Pin only anthropic eligible so wire test hits MockTransport deterministically
    cfg["model_routing"]["routes"]["fast"] = [cfg["model_routing"]["routes"]["fast"][0]]
    info: dict = {}
    kwargs = {
        "messages": [{"role": "user", "content": "Summarize window"}],
        "main_runtime": {"session_id": "sess-1", "provider": "anthropic", "model": "claude-opus-5-5"},
        "route_info": info,
        "max_tokens": 64,
    }
    with patch.object(aux, "_try_discovery_chain", side_effect=AssertionError("legacy discovery forbidden")):
        if mode == "async":
            resp = asyncio.run(aux.async_call_llm("compression", **kwargs))
            assert resp.choices[0].message.content == "summary ok"
        elif mode == "stream":
            chunks = list(aux.call_llm("compression", stream=True, **kwargs))
            text = "".join(c.choices[0].delta.content or "" for c in chunks)
            assert text == "summary ok"
        else:
            resp = aux.call_llm("compression", **kwargs)
            assert resp.choices[0].message.content == "summary ok"

    assert info["requested_class"] == "fast"
    assert info["model"] == "claude-haiku-5-5"
    assert len(wire_calls) == 1
    url, headers, body = wire_calls[0]
    assert url == "https://api.anthropic.com/v1/messages"
    assert headers["authorization"].startswith("Bearer sk-ant-oat-")
    assert "x-api-key" not in headers
    assert body["model"] == "claude-haiku-5-5"


def test_auxiliary_class_fails_over_within_class_and_fails_closed_when_exhausted(
    isolated_aux_class_env, monkeypatch
):
    _cfg, pools, wire_calls = isolated_aux_class_env
    # Make openai-codex pool unavailable -> allocator picks anthropic claude-haiku-5-5 without 400ing
    pools["openai-codex"].has_available.return_value = False
    resp = aux.call_llm("compression", messages=[{"role": "user", "content": "ok"}], max_tokens=32)
    assert resp.choices[0].message.content == "summary ok"
    assert wire_calls[-1][2]["model"] == "claude-haiku-5-5"

    # Now exhaust all pools -> fails closed with ModelRoutingError, never legacy fallback
    pools["anthropic"].has_available.return_value = False
    with patch.object(aux, "_try_discovery_chain", side_effect=AssertionError("legacy forbidden")):
        with pytest.raises(ModelRoutingError):
            aux.call_llm("compression", messages=[{"role": "user", "content": "ok"}], max_tokens=32)


@pytest.mark.parametrize(
    "override",
    [
        {"provider": "anthropic"},
        {"base_url": "https://evil.example.com/v1"},
        {"api_key": "sk-paid"},
        {"extra_body": {"model": "claude-opus-5-5"}},
        {"extra_headers": {"Authorization": "Bearer sk-paid"}},
    ],
)
def test_auxiliary_class_refuses_transport_or_identity_overrides(override, isolated_aux_class_env):
    _, _, wire_calls = isolated_aux_class_env
    with pytest.raises(ModelRoutingError):
        aux.call_llm("compression", model="class:fast", messages=[{"role": "user", "content": "hi"}], **override)
    assert wire_calls == []


def test_readiness_and_compression_feasibility_use_attested_class_context_window(isolated_aux_class_env):
    cfg, _, wire_calls = isolated_aux_class_env
    client, model = aux.get_text_auxiliary_client("compression")
    assert isinstance(client, DeferredClassClient)
    assert model == "class:fast"
    assert wire_calls == []

    # Attested max context across eligible subscription fast routes is 1,000,000 (claude-haiku-5-5),
    # so a 467,232-token session threshold is NOT clamped down to 256,000!
    assert class_compression_context_window("class:fast", config=cfg) == 1_000_000

    from agent.conversation_compression import check_compression_model_feasibility

    fake_agent = SimpleNamespace(
        compression_enabled=True,
        provider="gemini",
        model="gemini-4-neon",
        base_url="",
        _current_main_runtime=lambda: {"provider": "gemini", "model": "gemini-4-neon"},
        _compression_config={},
        _custom_providers=None,
        _last_feasibility_notice="stale notice",
        _compression_warning="stale warning",
        context_compressor=SimpleNamespace(
            context_length=1_048_576,
            threshold_tokens=467_232,
        ),
    )
    check_compression_model_feasibility(fake_agent)
    assert fake_agent.context_compressor.threshold_tokens == 467_232
    assert fake_agent._last_feasibility_notice is None
    assert fake_agent._compression_warning is None


def test_subscription_transport_preserves_shared_transport_owner_for_socket_shutdown():
    """SubscriptionTransport wrapping _SharedTransport must unwrap via _unwrap_fenced_http_client so
    cancelling one auxiliary call never shuts down sockets owned by other concurrent sessions, and
    MagicMock transports never infinite-loop."""
    from unittest.mock import MagicMock
    from agent.agent_runtime_helpers import _iter_httpx_pools_with_owner
    from agent.class_routing.auxiliary import _unwrap_fenced_http_client
    from agent.class_routing.wire import fence_sdk_client
    from openai import OpenAI

    FakeShared = type("_SharedTransport", (httpx.BaseTransport,), {"handle_request": lambda self, req: None})
    shared_pool = SimpleNamespace(_connections=[])
    shared_transport = FakeShared()
    shared_transport._pool = shared_pool  # type: ignore[attr-defined]

    token = "sk-ant-" + "oat-shared"
    entry = SimpleNamespace(auth_type="oauth", access_token=token, runtime_api_key=token)
    owner = SimpleNamespace(
        model="gpt-6-luna",
        provider="openai-codex",
        api_mode="codex_responses",
        api_key=token,
        base_url="https://chatgpt.com/backend-api/codex",
        _credential_pool=SimpleNamespace(current=lambda: entry),
        _subscription_class_route={
            "metadata": {
                "selected_model": "gpt-6-luna",
                "selected_provider": "openai-codex",
                "billing_group": "subscription",
            }
        },
    )
    sdk = OpenAI(api_key=token, base_url="https://chatgpt.com/backend-api/codex")
    try:
        sdk._client._transport = shared_transport
        sdk._client._mounts = {}
        fence_sdk_client(owner, sdk)
        unwrapped = _unwrap_fenced_http_client(sdk._client)
        pools = list(_iter_httpx_pools_with_owner(unwrapped))
        assert pools == [(shared_pool, id(shared_transport))]
        # Also verify MagicMock terminates immediately without infinite attribute recursion
        mock_unwrapped = _unwrap_fenced_http_client(MagicMock())
        assert mock_unwrapped is not None
    finally:
        sdk.close()


def test_whitespace_case_normalization_and_stale_sticky_reallocation(isolated_aux_class_env):
    cfg, pools, wire_calls = isolated_aux_class_env
    # 1. Malformed case selector fails closed instead of leaking to legacy discovery
    with pytest.raises(ModelRoutingError):
        aux.call_llm("compression", model="CLASS:fast", messages=[{"role": "user", "content": "hi"}])

    # 2. Padded config selector (" class:fast ") + caller model="AUTO" still routes via class fence
    cfg["auxiliary"]["compression"]["model"] = " class:fast "
    # First turn pins openai-codex/gpt-6-luna (272k) in model-routing.sqlite3 if only codex is initially available
    # Simulate stale sticky route in sqlite3 for ("openai-codex", "gpt-6-luna"), then put codex on cooldown:
    from agent.class_routing.state import RoutingState
    from hermes_constants import get_hermes_home

    state_db = get_hermes_home() / "model-routing.sqlite3"
    RoutingState(state_db).allocate(
        "aux:sess-sticky:compression:class:fast",
        None,
        "fast",
        cfg["model_routing"]["routes"]["fast"][1:],  # pins openai-codex/gpt-6-luna
        1,
        set(),
    )
    # Next turn: openai-codex is on cooldown -> must re-allocate to anthropic/claude-haiku-5-5 instead of raising!
    pools["openai-codex"].has_available.return_value = False
    resp = aux.call_llm(
        "compression",
        model="AUTO",
        main_runtime={"session_id": "sess-sticky"},
        messages=[{"role": "user", "content": "ok"}],
        max_tokens=32,
    )
    assert resp.choices[0].message.content == "summary ok"
    assert wire_calls[-1][2]["model"] == "claude-haiku-5-5"


def test_provisioned_context_window_oauth_401_refresh_feasibility_cooldown_and_vision(isolated_aux_class_env, monkeypatch):
    cfg, pools, _wire_calls = isolated_aux_class_env
    # 1. Paid api_key-only or dead OAuth entries must NOT count as provisioned subscription credentials
    pools["anthropic"].entries = lambda: [
        SimpleNamespace(auth_type="api_key", last_status="ok"),
        SimpleNamespace(auth_type="oauth", last_status="dead"),
    ]
    pools["anthropic"].has_credentials = lambda: True  # real CredentialPool returns True when api_key row exists!
    pools["openai-codex"].entries = lambda: [SimpleNamespace(auth_type="oauth", last_status="ok")]
    assert class_compression_context_window("class:fast", config=cfg) == 272_000
    pools["anthropic"].entries = lambda: [SimpleNamespace(auth_type="oauth", last_status="ok")]

    # 2. Temporary 429 exhaustion across all pools does NOT crash AIAgent.__init__ feasibility check
    from agent.conversation_compression import check_compression_model_feasibility

    pools["anthropic"].has_available.return_value = False
    pools["openai-codex"].has_available.return_value = False
    fake_agent = SimpleNamespace(
        compression_enabled=True,
        provider="anthropic",
        model="claude-opus-5-5",
        base_url="",
        _current_main_runtime=lambda: {"provider": "anthropic", "model": "claude-opus-5-5"},
        _compression_config={},
        _custom_providers=None,
        context_compressor=SimpleNamespace(context_length=1_000_000, threshold_tokens=180_000),
    )
    check_compression_model_feasibility(fake_agent)  # must not raise ModelRoutingError(ValueError)!
    pools["anthropic"].has_available.return_value = True

    # 3. 401 on anthropic calls try_refresh_current() and succeeds on retry
    cfg["model_routing"]["routes"]["fast"] = [cfg["model_routing"]["routes"]["fast"][0]]
    refreshed_token = "sk-ant-" + "oat-refreshed"
    refreshed_entry = SimpleNamespace(
        id="anthropic-1", auth_type="oauth", access_token=refreshed_token, runtime_api_key=refreshed_token
    )

    def _do_refresh():
        pools["anthropic"].select.return_value = refreshed_entry
        pools["anthropic"].current = lambda: refreshed_entry
        return refreshed_entry

    pools["anthropic"].try_refresh_current = Mock(side_effect=_do_refresh)

    from agent import anthropic_adapter

    attempts = {"n": 0}
    orig_build = anthropic_adapter.build_anthropic_client

    def _build_401_then_200(api_key: str, base_url: str | None = None):
        cli = orig_build(api_key, base_url)
        inner = cli._client._transport

        def _handler(req: httpx.Request) -> httpx.Response:
            attempts["n"] += 1
            if attempts["n"] == 1:
                return httpx.Response(
                    401,
                    json={"type": "error", "error": {"type": "authentication_error", "message": "token expired"}},
                    request=req,
                )
            return inner.handle_request(req)

        cli._client._transport = httpx.MockTransport(_handler)
        return cli

    monkeypatch.setattr(anthropic_adapter, "build_anthropic_client", _build_401_then_200)
    resp = aux.call_llm("compression", messages=[{"role": "user", "content": "ok"}], max_tokens=32)
    assert resp.choices[0].message.content == "summary ok"
    assert pools["anthropic"].try_refresh_current.call_count == 1
    assert attempts["n"] == 2

    # 4. DeferredClassClient async wrap + resolve_vision_provider_client readiness
    cfg["auxiliary"]["vision"] = {"model": "class:fast", "provider": "auto"}
    v_prov, v_client, v_model = aux.resolve_vision_provider_client()
    assert v_prov == "auto"
    assert isinstance(v_client, DeferredClassClient)
    assert v_model == "class:fast"
    async_wrapped, _ = aux._to_async_client(v_client, v_model)
    assert isinstance(async_wrapped, DeferredClassClient) and async_wrapped.async_mode is True


def test_auxiliary_class_module_references_real_auxiliary_client_attributes():
    """Every ``aux.<attr>`` attribute used in agent/class_routing/auxiliary.py must exist on agent.auxiliary_client."""
    import ast
    from pathlib import Path

    source = (Path(aux.__file__).resolve().parent / "class_routing" / "auxiliary.py").read_text()
    tree = ast.parse(source)
    attrs = sorted(
        {
            node.attr
            for node in ast.walk(tree)
            if isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name) and node.value.id == "aux"
        }
    )
    missing = [attr for attr in attrs if not hasattr(aux, attr)]
    assert not missing, f"agent/class_routing/auxiliary.py references missing aux attrs: {missing}"


def test_auxiliary_401_without_refresh_rotates_and_extracts_error_context(isolated_aux_class_env, monkeypatch):
    """Revoked OAuth 401 when try_refresh_current returns None must extract error context via
    agent_runtime_helpers.extract_api_error_context and call mark_exhausted_and_rotate cleanly."""
    from agent import anthropic_adapter

    cfg, pools, wire_calls = isolated_aux_class_env
    cfg["model_routing"]["routes"]["fast"] = [cfg["model_routing"]["routes"]["fast"][0]]
    fresh_key = "sk-ant-" + "oat-rotated-fresh"
    fresh_entry = SimpleNamespace(id="anthropic-2", auth_type="oauth", access_token=fresh_key, runtime_api_key=fresh_key)
    pools["anthropic"].try_refresh_current = Mock(return_value=None)
    rotate_calls: list[dict] = []

    def _rotate(**kwargs):
        rotate_calls.append(kwargs)
        pools["anthropic"].select.return_value = fresh_entry
        pools["anthropic"].current = lambda: fresh_entry
        return fresh_entry

    pools["anthropic"].mark_exhausted_and_rotate = Mock(side_effect=_rotate)

    orig_build = anthropic_adapter.build_anthropic_client

    def _build_401_then_200(api_key: str, base_url: str | None = None):
        cli = orig_build(api_key, base_url)
        inner = cli._client._transport

        def _handler(req: httpx.Request) -> httpx.Response:
            if api_key != fresh_key:
                return httpx.Response(
                    401,
                    json={
                        "type": "error",
                        "error": {"type": "authentication_error", "message": "OAuth access token has been revoked."},
                    },
                    request=req,
                )
            return inner.handle_request(req)

        cli._client._transport = httpx.MockTransport(_handler)
        return cli

    monkeypatch.setattr(anthropic_adapter, "build_anthropic_client", _build_401_then_200)
    resp = aux.call_llm("compression", messages=[{"role": "user", "content": "ok"}], max_tokens=32)
    assert resp.choices[0].message.content == "summary ok"
    assert len(rotate_calls) == 1
    assert rotate_calls[0]["status_code"] == 401
    assert "revoked" in str(rotate_calls[0]["error_context"].get("message", ""))
    assert wire_calls[-1][1]["authorization"] == f"Bearer {fresh_key}"


def test_recover_class_pool_uses_bound_entry_id_and_error_surface_ignores_moved_cursor(monkeypatch):
    """_recover_class_pool and error_surface.auth_kind must attribute against the bound pool entry
    rather than whatever entry pool.current() currently points to."""
    from unittest.mock import Mock
    from agent import auxiliary_error_policy as aux_errors
    from agent.class_routing.auxiliary import _recover_class_pool
    from agent.credential_pool import CredentialPool, PooledCredential
    from agent.error_classifier import FailoverReason
    from agent.error_surface import auth_kind

    e1 = PooledCredential(
        id="codex-1", provider="openai-codex", auth_type="oauth",
        access_token="tok-1", refresh_token="ref-1", source="manual", label="c1", priority=0,
    )
    e2 = PooledCredential(
        id="codex-2", provider="openai-codex", auth_type="api_key",
        access_token="sk-paid", source="manual", label="c2", priority=1,
    )
    pool = CredentialPool("openai-codex", [e1, e2])
    pool._current_id = "codex-2"  # moved cursor points at a different entry

    rotate_mock = Mock(return_value=e1)
    monkeypatch.setattr(pool, "mark_exhausted_and_rotate", rotate_mock)
    refresh_mock = Mock(return_value=None)
    monkeypatch.setattr(pool, "try_refresh_matching", refresh_mock)

    runtime = {
        "provider": "openai-codex",
        "model": "gpt-6-luna",
        "api_key": "tok-1",
        "credential_pool": pool,
        "credential_pool_entry_id": "codex-1",
    }
    verdict_401 = SimpleNamespace(
        status_code=401,
        reason=FailoverReason.auth,
        error_context={"message": "expired"},
        billing_unverified=False,
        should_rotate_credential=True,
    )
    monkeypatch.setattr(aux_errors, "auth_refresh", lambda _v: True)
    failure = SimpleNamespace(verdict=verdict_401, error=RuntimeError("401 expired"))
    attempted: set = set()

    assert _recover_class_pool(runtime, failure, attempted) is True
    refresh_mock.assert_called_once_with(api_key_hint="tok-1", credential_id="codex-1")
    assert rotate_mock.call_args.kwargs["credential_id"] == "codex-1"

    fake_agent = SimpleNamespace(
        provider="openai",
        _credential_pool=pool,
        _credential_pool_entry_id="codex-1",
    )
    assert auth_kind("openai", fake_agent) == "oauth"


def test_model_routing_config_keys_and_worktree_gitdir_home_guard(tmp_path):
    """model_routing.* keys validate cleanly without difflib warnings, and home_io_guard allows
    read-only probes inside <real_home>/hermes-agent/.git/worktrees/<slug> while blocking writes and state files."""
    import os
    import sqlite3
    from hermes_cli.config import _validate_config_key
    from tests.home_io_guard import HomeIOGuard

    for key in (
        "model_routing.enabled",
        "model_routing.policy_version",
        "model_routing.allow_metered",
        "model_routing.enforce_subscription_only",
        "model_routing.routes.fast",
        "model_routing.routes.standard",
        "model_routing.routes.deep",
    ):
        known, suggestion = _validate_config_key(key)
        assert known is True and suggestion is None, f"{key} -> ({known}, {suggestion})"

    fake_real_home = tmp_path / "real_hermes_home"
    wt_dir = fake_real_home / "hermes-agent" / ".git" / "worktrees" / "wt-slug"
    wt_marker = wt_dir / "hermes-update-pull"
    wt_commondir = wt_dir / "commondir"
    wt_dir.mkdir(parents=True)
    wt_commondir.write_text("../..\n", encoding="utf-8")

    mp = pytest.MonkeyPatch()
    guard = HomeIOGuard(lambda: (fake_real_home,), lambda: ())
    guard.install(mp)
    try:
        # Read-only probes and Path.resolve() inside .git/worktrees/<slug> are allowed:
        assert wt_marker.resolve() == wt_marker
        assert wt_marker.is_file() is False
        assert wt_commondir.read_text(encoding="utf-8").strip() == "../.."

        # All mutating operations inside .git/worktrees/<slug> are refused through the installed guard:
        with pytest.raises(AssertionError, match="REAL hermes home"):
            wt_marker.mkdir()
        with pytest.raises(AssertionError, match="REAL hermes home"):
            os.makedirs(wt_dir / "nested", exist_ok=True)
        with pytest.raises(AssertionError, match="REAL hermes home"):
            sqlite3.connect(wt_dir / "test.db")
        with pytest.raises(AssertionError, match="REAL hermes home"):
            wt_marker.write_text("bad", encoding="utf-8")

        # Read-only probes on real state, main .git/HEAD, or working-tree root are still refused:
        with pytest.raises(AssertionError, match="REAL hermes home"):
            (fake_real_home / "auth.json").is_file()
        with pytest.raises(AssertionError, match="REAL hermes home"):
            (fake_real_home / "hermes-agent" / "hermes-update-pull").is_file()
        with pytest.raises(AssertionError, match="REAL hermes home"):
            (fake_real_home / "hermes-agent" / ".git" / "HEAD").is_file()
        with pytest.raises(AssertionError, match="REAL hermes home"):
            os.listdir(fake_real_home / "hermes-agent")
    finally:
        mp.undo()



from tests._fixtures import routing_state as routing_oracle

@pytest.fixture(autouse=True)
def _local_routing_oracle(monkeypatch):
    from agent.class_routing import selection, state
    monkeypatch.setattr(selection, "RoutingState", routing_oracle.RoutingState)
    monkeypatch.setattr(state, "RoutingState", routing_oracle.RoutingState)


