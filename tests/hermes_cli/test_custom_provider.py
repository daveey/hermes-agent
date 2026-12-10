"""Custom provider behavior contracts."""

from unittest.mock import patch
import pytest
from hermes_cli import model_setup_flows_custom as flows
import copy
from hermes_cli.config import _normalize_custom_provider_entry, get_compatible_custom_providers, providers_dict_to_custom_providers
from hermes_cli.config import apply_custom_provider_tls_to_client_kwargs, get_custom_provider_tls_settings


# #2513: a blank context-length prompt in the custom-endpoint wizard tells the user whether the
# runtime resolver detected a value or will run on the silent default.
@pytest.mark.parametrize("resolved, expect", [
    (200_000, "auto-detected"),
    (None, "using the default"),
])
def test_blank_context_length_reports_detection_outcome(capsys, resolved, expect):
    from agent.model_metadata import DEFAULT_FALLBACK_CONTEXT
    with patch("agent.model_metadata.get_model_context_length",
               return_value=resolved if resolved is not None else DEFAULT_FALLBACK_CONTEXT):
        flows._report_context_length_detection("some-model", "http://localhost:8000/v1", "k")
    assert expect in capsys.readouterr().out


def test_probe_failure_never_blocks_the_save(capsys):
    with patch("agent.model_metadata.get_model_context_length", side_effect=RuntimeError("boom")):
        flows._report_context_length_detection("some-model", "http://x/v1", "")
    assert capsys.readouterr().out == ""


# Regression: _normalize_custom_provider_entry must never mutate its input.
#
# Provider entries frequently alias cached config dicts (load_config_readonly()
# shares one dict process-wide). The normalizer's alias rewrites
# (api_key_env -> key_env, camelCase -> snake_case) used to write INTO the
# caller's entry, corrupting the shared cache for every subsequent reader.
def test_normalizer_does_not_mutate_entry_api_key_env():
    entry = {"base_url": "https://x.example/v1", "api_key_env": "MY_KEY"}
    snapshot = copy.deepcopy(entry)
    out = _normalize_custom_provider_entry(entry, provider_key="p")
    assert entry == snapshot, "input entry must not gain key_env"
    assert out is not None and out.get("key_env") == "MY_KEY"


def test_normalizer_does_not_mutate_entry_camel_aliases():
    entry = {"baseUrl": "https://x.example/v1", "apiKey": "sk-test-not-real"}
    snapshot = copy.deepcopy(entry)
    _normalize_custom_provider_entry(entry, provider_key="p")
    assert entry == snapshot, "camelCase aliasing must not write into the input"


def test_providers_dict_roundtrip_leaves_cached_config_untouched():
    config = {
        "providers": {
            "myprov": {
                "base_url": "https://x.example/v1",
                "api_key_env": "MY_KEY",
                "models": {"m1": {"context_length": 8192}},
            }
        }
    }
    snapshot = copy.deepcopy(config)
    providers_dict_to_custom_providers(config["providers"])
    assert config == snapshot

    get_compatible_custom_providers(config)
    assert config == snapshot


def test_normalized_models_mapping_is_not_shared_with_input():
    entry = {
        "base_url": "https://x.example/v1",
        "api_key": "sk-test-not-real",
        "models": {"m1": {}},
    }
    out = _normalize_custom_provider_entry(entry, provider_key="p")
    assert out is not None
    out["models"]["injected"] = {}
    assert "injected" not in entry["models"], (
        "normalized models mapping must not alias the caller's dict"
    )


# Tests for per-provider TLS settings in custom_providers config.
def test_get_custom_provider_tls_settings_matches_base_url():
    providers = [
        {
            "name": "Ollama",
            "base_url": "https://ollama.example.com/v1",
            "ssl_ca_cert": "/etc/ssl/mkcert-root.pem",
        }
    ]
    tls = get_custom_provider_tls_settings(
        "https://ollama.example.com/v1/",
        custom_providers=providers,
    )
    assert tls == {"ssl_ca_cert": "/etc/ssl/mkcert-root.pem"}


def test_apply_custom_provider_tls_to_client_kwargs():
    client_kwargs = {"api_key": "x", "base_url": "https://ollama.example.com/v1"}
    providers = [
        {
            "name": "Ollama",
            "base_url": "https://ollama.example.com/v1",
            "ssl_ca_cert": "/etc/ssl/mkcert-root.pem",
            "ssl_verify": True,
        }
    ]
    apply_custom_provider_tls_to_client_kwargs(
        client_kwargs,
        "https://ollama.example.com/v1",
        custom_providers=providers,
    )
    assert client_kwargs["ssl_ca_cert"] == "/etc/ssl/mkcert-root.pem"
    assert client_kwargs["ssl_verify"] is True
