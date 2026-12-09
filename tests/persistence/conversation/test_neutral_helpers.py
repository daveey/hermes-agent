"""Shared storage-value contracts work without loading a database backend."""

import json
import subprocess
import sys
from pathlib import Path

from persistence.authority.payloads import _sqlite_payload_json, _sqlite_text
from persistence.authority.terminal import encode_result, load_result
from persistence.conversation.continuation import _walk_compression_chain, bot_chat_title_released
from persistence.conversation.session_records import _list_entry, _recency_entry, session_record
from persistence.conversation.sessions import SessionLineageKind, TitleSource
from persistence.conversation.transcript.rows import _decode_content, _encode_content


def test_neutral_helpers_import_with_sqlite_unavailable():
    code = '''
import importlib
import importlib.abc
import pkgutil
import sys

class NoSQLite(importlib.abc.MetaPathFinder):
    def find_spec(self, fullname, path=None, target=None):
        if fullname == "sqlite3" or fullname.startswith(("sqlite3.", "tests._fixtures.persistence_sqlite")):
            raise AssertionError("backend import: " + fullname)

sys.meta_path.insert(0, NoSQLite())
import persistence.conversation.transcript as transcript
for module in pkgutil.walk_packages(transcript.__path__, transcript.__name__ + "."):
    importlib.import_module(module.name)
for name in ("persistence.conversation.session_records", "persistence.conversation.previews",
             "persistence.conversation.continuation", "persistence.authority.payloads",
             "persistence.authority.coordination_rules", "persistence.authority.terminal"):
    importlib.import_module(name)
'''
    result = subprocess.run(
        [sys.executable, "-c", code], cwd=Path(__file__).resolve().parents[3],
        capture_output=True, text=True, timeout=30, check=False,
    )
    assert result.returncode == 0, result.stderr


def test_session_projections_keep_markers_and_listing_fallbacks():
    row = {
        "id": "child", "started_at": 1_700_000_000.0, "last_active": 1_700_000_010.0,
        "last_read_at": 1_700_000_005.0, "title_source": "user",
        "model_config": json.dumps({"_delegate_from": "owner", "_branched_from": "branch"}),
        "_lineage_ids": ["root", "child"],
    }
    record = session_record(row)
    entry = _list_entry(None, row, compact=True)
    assert record.lineage_kind is SessionLineageKind.DELEGATE
    assert record.lineage_origin_id == "owner"
    assert record.branched_from == "branch"
    assert record.title_source is TitleSource.USER
    assert entry.session == record
    assert entry.unread and entry.compact
    assert entry.lineage_ids == ("root", "child")
    assert _recency_entry(row).last_active == row["last_active"]


def test_content_codec_escapes_the_reserved_prefix_without_changing_parts():
    literal = '\x00json:{"not": "structured"}'
    structured = [{"type": "text", "text": "hello"}, {"type": "image_url", "image_url": "url"}]
    assert _decode_content(_encode_content(literal)) == literal
    assert _decode_content(_encode_content(structured)) == structured
    assert _decode_content('\x00json:broken') == '\x00json:broken'


def test_receipt_text_and_payload_keep_their_distinct_surrogate_contracts():
    assert _sqlite_text("\ud83d\ude00") == "😀"
    assert _sqlite_text("\ud800") == "�"
    payload = {"pair": "\ud83d\ude00", "lone": "\ud800"}
    encoded = _sqlite_payload_json(payload)
    encoded.encode("utf-8")
    assert json.loads(encoded) == {"pair": "😀", "lone": "\ud800"}
    value = {"result": {"messages": [{"role": "assistant", "content": "reply"}], "final_response": "reply"}}
    stored = encode_result(value)
    assert stored["result"]["messages"][0]["content"] is None
    assert load_result(json.dumps(stored)) == value
    assert load_result(json.dumps(encode_result({"_stored": {"raw": "user value"}}))) == {
        "_stored": {"raw": "user value"},
    }


def test_continuation_walk_and_canonical_title_release_keep_boundaries():
    children = {"root": "child", "child": "tip", "tip": "root"}
    assert _walk_compression_chain("root", lambda sid: {"id": children[sid]}) == ["root", "child", "tip"]
    assert bot_chat_title_released(True, False, "session_reset")
    assert not bot_chat_title_released(True, True, "session_reset")
    assert not bot_chat_title_released(True, False, "ws_orphan_reap")
