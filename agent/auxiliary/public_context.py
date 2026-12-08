"""Public-text-only projection for optional background predictors.

This is a copy, never a rewrite of the primary prompt/cached transcript. Opaque
provider replay fields and metadata are deliberately not recursively flattened.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping
from typing import Any

from agent.conversation_compression_scaffolding import (
    _strip_stale_todo_snapshot_from_row, is_user_role_scaffolding,
)
from agent.message_metadata import is_compaction_scaffolding, typed_ask_text
from agent.redact import redact_sensitive_text
from agent.think_scrubber import THINK_TAG_NAMES
from session_rules.turns import is_ephemeral_scaffolding, user_originated_turn_view

# Share the runtime vocabulary so newly supported model reasoning stays private.
_PRIVATE_TAG_NAMES = (*THINK_TAG_NAMES, "analysis", "system", "system-reminder",
                      "memory-context", "project_context", "tool_call", "tool_result")
_PRIVATE_TAG = re.compile(
    r"<(/?)(" + "|".join(re.escape(tag) for tag in _PRIVATE_TAG_NAMES) + r")\b[^>]*>",
    re.IGNORECASE,
)
_PUBLIC_CHANNELS = (None, "final", "commentary")


def _strip_private_blocks(text: str) -> str:
    pieces, stack = [], []
    cursor = 0
    for match in _PRIVATE_TAG.finditer(text):
        if not stack:
            pieces.append(text[cursor:match.start()])
        tag = match[2].lower()
        if not match[1]:
            stack.append(tag)
        elif stack and stack[-1] == tag:
            stack.pop()
        cursor = match.end()
    if not stack:
        pieces.append(text[cursor:])
    return "".join(pieces)


def _text_content(content: Any) -> str:
    if isinstance(content, str):
        return content
    if not isinstance(content, list):
        return ""
    return "".join(
        part["text"] for part in content
        if isinstance(part, Mapping) and part.get("type") in ("text", "input_text", "output_text")
        and part.get("channel") in _PUBLIC_CHANNELS and isinstance(part.get("text"), str)
    )


def extract_public_turns(messages: Iterable[Any], max_chars: int = 10000) -> list[dict[str, str]]:
    """Return recent user/assistant text with a TOTAL content-character budget.

    Only allowlisted text blocks/channels survive: no system/developer rows,
    tool outputs/arguments, reasoning, images, or provider sidecars. Prefer the
    stamped typed ask when Hermes appended private context to a user row. Strip
    inline private blocks and force credential redaction BEFORE taking the tail,
    so truncation cannot hide an opening tag or split a credential detector.
    Plain user/assistant prose is presumed public; arbitrary unmarked prompt
    injections cannot be distinguished from prose by any role-based filter.
    """
    if max_chars <= 0:
        return []
    public = []
    for message in messages:
        if not isinstance(message, Mapping) or message.get("role") not in ("user", "assistant"):
            continue
        message = dict(message)
        if message.get("channel") not in _PUBLIC_CHANNELS:
            continue
        # Live final-admission holds and recovery pairs are private for BOTH roles,
        # even before end_turn removes them from the primary history.
        if is_ephemeral_scaffolding(message) or is_compaction_scaffolding(message):
            continue
        if message["role"] == "user":
            if is_user_role_scaffolding(message):
                continue
            view = user_originated_turn_view(message)
            if view is None:
                continue
            ask = typed_ask_text(message)
            text = ask if ask is not None else _text_content(_strip_stale_todo_snapshot_from_row(view))
        else:
            text = _text_content(message.get("content"))
        text = redact_sensitive_text(_strip_private_blocks(text), force=True).strip()
        if text:
            public.append({"role": message["role"], "content": text})
    bounded = []
    for message in reversed(public):
        if max_chars <= 0:
            break
        text = message["content"][-max_chars:]
        bounded.append({"role": message["role"], "content": text})
        max_chars -= len(text)
    return list(reversed(bounded))
