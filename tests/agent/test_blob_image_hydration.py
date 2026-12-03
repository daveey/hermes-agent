"""Tests for wire-copy hydration of Aurora Control Plane blob:// image URIs."""

from __future__ import annotations

import base64
from unittest.mock import patch

from agent.auxiliary_client import _convert_openai_images_to_anthropic
from agent.blob_image_hydration import (
    _MAX_BLOB_BYTES,
    clear_blob_cache,
    hydrate_blob_image_urls,
    resolve_blob_image_url,
)
from hermes_cli.control_plane import ControlPlaneClient, ControlPlaneError

_PNG_BYTES = b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR"
_PNG_B64 = base64.b64encode(_PNG_BYTES).decode("ascii")
_EXPECTED_DATA_URL = f"data:image/png;base64,{_PNG_B64}"
_BLOB_ID = "d9881e56-c121-410f-860b-a2e5b4d48b24"


def test_hydrates_openai_image_url_dict_shape():
    clear_blob_cache()
    orig_part = {"type": "image_url", "image_url": {"url": f"blob://{_BLOB_ID}", "detail": "high"}}
    msgs = [{"role": "user", "content": [{"type": "text", "text": "hello"}, orig_part]}]

    count = hydrate_blob_image_urls(msgs, fetcher=lambda bid: (_PNG_BYTES, "image/png"))

    assert count == 1
    # Copy-on-write: original part dict untouched.
    assert orig_part["image_url"]["url"] == f"blob://{_BLOB_ID}"
    assert msgs[0]["content"][1] == {
        "type": "image_url",
        "image_url": {"url": _EXPECTED_DATA_URL, "detail": "high"},
    }


def test_hydrates_codex_input_image_string_shape():
    clear_blob_cache()
    msgs = [{"role": "user", "content": [{"type": "input_image", "image_url": f"blob://{_BLOB_ID}"}]}]

    count = hydrate_blob_image_urls(msgs, fetcher=lambda bid: (_PNG_BYTES, "image/png; charset=binary"))

    assert count == 1
    assert msgs[0]["content"][0] == {"type": "input_image", "image_url": _EXPECTED_DATA_URL}


def test_hydrates_anthropic_image_url_source_shape():
    clear_blob_cache()
    msgs = [
        {
            "role": "user",
            "content": [{"type": "image", "source": {"type": "url", "url": f"blob://{_BLOB_ID}"}}],
        }
    ]

    count = hydrate_blob_image_urls(msgs, fetcher=lambda bid: (_PNG_BYTES, "image/png"))

    assert count == 1
    assert msgs[0]["content"][0] == {
        "type": "image",
        "source": {"type": "base64", "media_type": "image/png", "data": _PNG_B64},
    }


def test_degrades_missing_or_invalid_blobs_to_screenshot_placeholder():
    clear_blob_cache()
    msgs = [
        {
            "role": "user",
            "content": [
                {"type": "text", "text": "check this"},
                {"type": "image_url", "image_url": {"url": f"blob://{_BLOB_ID}"}},
                {"type": "input_image", "image_url": "blob://../escape"},
                {"type": "image_url", "image_url": {"url": "blob://not-an-image"}},
            ],
        }
    ]

    def _fetcher(bid: str):
        if bid == _BLOB_ID:
            raise ControlPlaneError("HTTP 404", status=404)
        return (b"plain text", "text/plain")

    count = hydrate_blob_image_urls(msgs, fetcher=_fetcher)

    assert count == 3
    assert msgs[0]["content"] == [
        {"type": "text", "text": "check this"},
        {"type": "text", "text": "[screenshot]"},
        {"type": "text", "text": "[screenshot]"},
        {"type": "text", "text": "[screenshot]"},
    ]


def test_degrades_oversized_blob():
    clear_blob_cache()
    oversized = b"x" * (_MAX_BLOB_BYTES + 1)
    assert resolve_blob_image_url(f"blob://{_BLOB_ID}", fetcher=lambda _: (oversized, "image/png")) is None


def test_leaves_https_and_data_urls_untouched():
    clear_blob_cache()
    msgs = [
        {
            "role": "user",
            "content": [
                {"type": "image_url", "image_url": {"url": "https://example.com/a.png"}},
                {"type": "image_url", "image_url": {"url": _EXPECTED_DATA_URL}},
            ],
        }
    ]
    called = False

    def _fetcher(_bid: str):
        nonlocal called
        called = True
        return (_PNG_BYTES, "image/png")

    assert hydrate_blob_image_urls(msgs, fetcher=_fetcher) == 0
    assert not called


def test_caches_default_fetcher_results():
    clear_blob_cache()
    calls = 0

    def _fake_get_blob(_self, bid: str, *, max_bytes=None):
        nonlocal calls
        calls += 1
        assert bid == _BLOB_ID
        return (_PNG_BYTES, "image/png")

    with patch.object(ControlPlaneClient, "get_blob", _fake_get_blob):
        u1 = resolve_blob_image_url(f"blob://{_BLOB_ID}")
        u2 = resolve_blob_image_url(f"blob://{_BLOB_ID}")

    assert u1 == _EXPECTED_DATA_URL
    assert u2 == _EXPECTED_DATA_URL
    assert calls == 1


def test_auxiliary_anthropic_conversion_hydrates_and_degrades_blob_urls():
    clear_blob_cache()
    msgs = [
        {
            "role": "user",
            "content": [
                {"type": "image_url", "image_url": {"url": f"blob://{_BLOB_ID}"}},
            ],
        }
    ]
    with patch.object(ControlPlaneClient, "get_blob", return_value=(_PNG_BYTES, "image/png")):
        out = _convert_openai_images_to_anthropic(msgs)
    assert out[0]["content"][0] == {
        "type": "image",
        "source": {"type": "base64", "media_type": "image/png", "data": _PNG_B64},
    }

    clear_blob_cache()
    with patch.object(ControlPlaneClient, "get_blob", side_effect=ControlPlaneError("404", status=404)):
        out_missing = _convert_openai_images_to_anthropic(msgs)
    assert out_missing[0]["content"][0] == {"type": "text", "text": "[screenshot]"}


def test_hydrates_multimodal_tool_envelope_copy_on_write():
    clear_blob_cache()
    orig_part = {"type": "image_url", "image_url": {"url": f"blob://{_BLOB_ID}"}}
    orig_env = {"_multimodal": True, "content": [{"type": "text", "text": "tool out"}, orig_part]}
    msgs = [{"role": "tool", "tool_call_id": "tc_1", "content": orig_env}]

    count = hydrate_blob_image_urls(msgs, fetcher=lambda _: (_PNG_BYTES, "image/png"))

    assert count == 1
    assert orig_env["content"][1]["image_url"]["url"] == f"blob://{_BLOB_ID}"
    assert msgs[0]["content"]["_multimodal"] is True
    assert msgs[0]["content"]["content"][1]["image_url"]["url"] == _EXPECTED_DATA_URL


def test_anthropic_and_codex_adapters_hydrate_and_degrade_blob_urls():
    from agent.anthropic_message_convert import _image_block_from_openai_url
    from agent.codex_responses_adapter import _input_image_part

    clear_blob_cache()
    with patch.object(ControlPlaneClient, "get_blob", return_value=(_PNG_BYTES, "image/png")):
        anth = _image_block_from_openai_url(f"blob://{_BLOB_ID}")
        codex = _input_image_part({"type": "image_url", "image_url": {"url": f"blob://{_BLOB_ID}"}}, keep_empty_url=False)
    assert anth == {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": _PNG_B64}}
    assert codex == {"type": "input_image", "image_url": _EXPECTED_DATA_URL}

    clear_blob_cache()
    with patch.object(ControlPlaneClient, "get_blob", side_effect=ControlPlaneError("404", status=404)):
        anth_miss = _image_block_from_openai_url(f"blob://{_BLOB_ID}")
        codex_miss = _input_image_part({"type": "image_url", "image_url": {"url": f"blob://{_BLOB_ID}"}}, keep_empty_url=False)
    assert anth_miss == {"type": "text", "text": "[screenshot]"}
    assert codex_miss == {"type": "input_text", "text": "[screenshot]"}


def test_get_blob_respects_max_bytes_limit():
    class _FakeResp:
        headers = {"Content-Type": "image/png"}
        def __init__(self):
            self.read_args = []
        def read(self, n=-1):
            self.read_args.append(n)
            return b"x" * (n if n and n > 0 else 100)
        def __enter__(self):
            return self
        def __exit__(self, *args):
            return False

    fake_resp = _FakeResp()
    client = ControlPlaneClient("http://127.0.0.1:8780", token="tok")
    with patch.object(client, "_open", return_value=fake_resp):
        data, ct = client.get_blob(_BLOB_ID, max_bytes=10)
    assert fake_resp.read_args == [11]
    assert len(data) == 11
    assert ct == "image/png"
