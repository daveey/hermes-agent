"""Explicit OpenAI Responses HTTP adapter; no discovery, SDK, retries or fallback."""

import json
import math
from collections.abc import Callable
from dataclasses import dataclass
from http.client import HTTPException
from typing import Any
from urllib.error import HTTPError
from urllib.parse import urlsplit, urlunsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

from evals._harness.dataset import Case, parse_json


class InferenceError(RuntimeError):
    """Inference transport/protocol failure, distinct from a wrong decision."""


@dataclass(frozen=True)
class OpenAISettings:
    base_url: str
    api_key: str
    timeout: float = 120.0

    def __post_init__(self) -> None:
        parts = urlsplit(self.base_url)
        if (parts.scheme not in {"http", "https"} or not parts.hostname
                or parts.username or parts.password or parts.query or parts.fragment):
            raise ValueError("OpenAI base URL must be an explicit http(s) URL without credentials/query/fragment")
        if not self.api_key.strip() or "\n" in self.api_key or "\r" in self.api_key:
            raise ValueError("an explicit OpenAI API key / pool token is required")
        if not math.isfinite(self.timeout) or self.timeout <= 0:
            raise ValueError("timeout must be finite and positive")

    @property
    def endpoint(self) -> str:
        parts = urlsplit(self.base_url)
        path = parts.path.rstrip("/")
        if not path.endswith("/responses"):
            path += "/responses"
        return urlunsplit((parts.scheme, parts.netloc, path, "", ""))


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        # A redirect must never forward a subscription token to a different host.
        return None


HTTPCall = Callable[[str, dict[str, Any], dict[str, str], float], dict[str, Any]]


def post_json(url: str, payload: dict[str, Any], headers: dict[str, str],
              timeout: float) -> dict[str, Any]:
    request = Request(url, data=json.dumps(payload, allow_nan=False).encode("utf-8"),
                      headers=headers, method="POST")
    try:
        with build_opener(_NoRedirect()).open(request, timeout=timeout) as response:
            result = parse_json(response.read().decode("utf-8"))
    except HTTPError as exc:
        # Deliberately omit server bodies (they can echo credentials).
        raise InferenceError(f"Responses HTTP {exc.code}") from exc
    except (OSError, HTTPException, ValueError, RecursionError) as exc:
        raise InferenceError(f"Responses transport/JSON error ({type(exc).__name__})") from exc
    if not isinstance(result, dict):
        raise InferenceError("Responses envelope must be an object")
    return result


@dataclass(frozen=True)
class Completion:
    text: str
    response_id: str | None
    usage: dict[str, Any] | None


class ResponsesAdapter:
    def __init__(self, settings: OpenAISettings, call: HTTPCall = post_json):
        self.settings = settings
        self.call = call

    def complete(self, case: Case, model: str, system_prompt: str) -> Completion:
        payload = {
            "model": model,
            "instructions": system_prompt,
            "input": [{"role": "user", "content": case.prompt}],
            "stream": False,
            "store": False,
        }
        result = self.call(self.settings.endpoint, payload, {
            "Authorization": f"Bearer {self.settings.api_key}",
            "Content-Type": "application/json",
        }, self.settings.timeout)
        return parse_completion(result)


def parse_completion(result: dict[str, Any]) -> Completion:
    if not isinstance(result, dict):
        raise InferenceError("Responses envelope must be an object")
    if result.get("error") or result.get("status") not in (None, "completed"):
        raise InferenceError("Responses request failed or did not complete")
    output = result.get("output")
    if not isinstance(output, list):
        raise InferenceError("Responses envelope has no output list")
    texts = []
    for item in output:
        if not isinstance(item, dict) or item.get("type") != "message":
            continue
        content = item.get("content")
        if not isinstance(content, list):
            raise InferenceError("Responses message has no content list")
        for part in content:
            if isinstance(part, dict) and part.get("type") == "output_text":
                if not isinstance(part.get("text"), str):
                    raise InferenceError("Responses output_text is not text")
                texts.append(part["text"])
            elif isinstance(part, dict) and part.get("type") == "refusal":
                # A model refusal is an observed non-JSON decision, not an outage.
                texts.append(str(part.get("refusal", "refused")))
    if not texts:
        raise InferenceError("Responses envelope contains no model text")
    response_id = result.get("id")
    usage = result.get("usage")
    return Completion("".join(texts), response_id if isinstance(response_id, str) else None,
                      usage if isinstance(usage, dict) else None)
