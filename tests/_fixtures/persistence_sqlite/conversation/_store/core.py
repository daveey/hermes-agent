"""Session row decoding, prompt cleanup and the kanban ownership reads."""


import json
import logging
import sqlite3
from typing import Any
from tests._fixtures.persistence_sqlite.conversation._store.sql_common import escape_like as _escape_like, _placeholders
from tests._fixtures.persistence_sqlite._holder import StoreHolder


logger = logging.getLogger("hermes_state")


_MAX_SAFE_MESSAGES = 20_000  # resume/export guard default


class SessionResumeTooLargeError(ValueError):
    def __init__(
        self, message_count: int, limit: int = _MAX_SAFE_MESSAGES, scope: str = "across its lineage",
    ):
        self.message_count, self.limit = message_count, limit
        self.scope = scope
        super().__init__(
            f"This session is too long to reload safely ({message_count} messages; limit {limit}). "
            "Start a fresh chat and keep a copy with the dashboard Sessions page's Export action or "
            "`hermes sessions export --format md --session-id <id>` (neither is capped), or raise the limit "
            "with `hermes config set sessions.max_resume_messages 0`."
        )


class SessionExportTooLargeError(ValueError):
    def __init__(self, session_id: str, message_count: int, limit: int = _MAX_SAFE_MESSAGES):
        self.session_id, self.message_count, self.limit = session_id, message_count, limit
        # User-facing refusal shared by every in-memory JSON/JSONL export (CLI and console).
        super().__init__(
            f"Session '{session_id}' has more than {limit:,} exportable messages; the JSON/JSONL "
            "backup is built in memory and capped per session. Use the dashboard Sessions page's streaming "
            "Export action, or set sessions.max_export_messages: 0 in config.yaml to disable the guard."
        )


_AUTO_PRUNE_STALE_OPEN_SOURCES: tuple[str, ...] = (
    "cli", "cron", "kanban", "acp", "api_server", "subagent", "tool", "recovered",
)


_IMPORT_MAX_SESSIONS, _IMPORT_MAX_MESSAGES_PER_SESSION, _IMPORT_MAX_TOTAL_MESSAGES = 500, 10_000, 50_000


_IMPORT_MAX_SESSION_BYTES, _IMPORT_MAX_TOTAL_BYTES = 5 * 1024 * 1024, 25 * 1024 * 1024


def _delete_unreferenced_system_prompts(conn) -> None:
    conn.execute(
        "DELETE FROM system_prompts WHERE NOT EXISTS ("
        "SELECT 1 FROM sessions WHERE sessions.system_prompt_hash = system_prompts.hash) AND NOT EXISTS ("
        "SELECT 1 FROM sessions WHERE sessions.tool_names = system_prompts.hash)"
    )


def _session_row_dict(row: sqlite3.Row) -> dict[str, Any]:
    data = dict(row)
    for column in ("system_prompt", "tool_names"):
        if f"_{column}_resolved" in data:
            resolved = data.pop(f"_{column}_resolved")
            if column in data:
                data[column] = resolved
    # Lift /new vs /branch markers out of model_config so list payloads
    # (which strip that heavy field) can still tell a reset sibling from
    # a genuine fork. Keep this a local helper: tests sometimes replace
    # the SessionDB name with a factory lambda.
    if not (data.get("_reset_from") and data.get("_branched_from")):
        raw = data.get("model_config")
        cfg = None
        if isinstance(raw, str) and raw:
            try:
                cfg = json.loads(raw)
            except (TypeError, ValueError):
                cfg = None
        elif isinstance(raw, dict):
            cfg = raw
        if isinstance(cfg, dict):
            if not data.get("_reset_from"):
                value = cfg.get("_reset_from")
                if isinstance(value, str) and value.strip():
                    data["_reset_from"] = value.strip()
            if not data.get("_branched_from"):
                value = cfg.get("_branched_from")
                if isinstance(value, str) and value.strip():
                    data["_branched_from"] = value.strip()
    return data


MAX_TITLE_LENGTH = 100


CANONICAL_BOT_CHAT_TITLE = "Bot Chat"


REACTIONS_METADATA_KEY = "reactions"


_CONVERSATION_ROW_COLUMNS = (
    "id, role, content, tool_call_id, tool_calls, tool_name, effect_disposition, "
    "finish_reason, reasoning, reasoning_content, reasoning_details, "
    "codex_reasoning_items, codex_message_items, platform_message_id, observed, "
    "_compressed_summary, timestamp, token_count, active, api_content, display_kind, display_metadata, message_uid, "
    "absorbed_message_uids, tool_call_uids, tool_call_uid"
)


def retag_kanban_worker_sessions(holder: StoreHolder, workspaces_root: str) -> int:
    """Retag legacy kanban worker rows from ``cli`` to ``kanban`` by cwd under the board's workspaces
    root; gated once per root via state_meta. Returns rows retagged."""
    prefix = str(workspaces_root).rstrip("/\\")
    if not prefix:
        return 0
    gate = f"kanban_worker_source_retagged:{prefix}"
    if holder.get_meta(gate) == "1":
        return 0
    def _do(conn):
        esc = _escape_like(prefix)
        cursor = conn.execute(
            "UPDATE sessions SET source = 'kanban' "
            "WHERE source = 'cli' AND (cwd = ? OR cwd LIKE ? ESCAPE '\\' "
            "OR cwd LIKE ? ESCAPE '\\')",
            (prefix, f"{esc}/%", f"{esc}\\\\%"),
        )
        # rowcount BEFORE set_meta reuses this cursor for its INSERT.
        retagged = cursor.rowcount or 0
        holder.set_meta(gate, "1", cursor=cursor)
        return retagged
    return holder._execute_write(_do)


def is_kanban_owned_session(holder: StoreHolder, session_id: str) -> bool:
    """True when this session — or any segment of the compression lineage a resume would
    materialize — belongs to the Kanban dispatcher (``source``/``created_source`` =
    ``'kanban'``): the transcript of a worker run, not a human conversation (#68779).

    Both columns are checked: ``source`` is live routing state the dispatcher tags
    (``HERMES_SESSION_SOURCE=kanban``) and the legacy retag rewrites, while immutable
    ``created_source`` survives later surface flips. The lineage is the VERIFIED
    compression chain (``_resume_lineage_ids``) — exactly the rows a resume loads — so a
    worker transcript stays kanban-owned across rotations, while a delegate/branch child
    of a worker (a DIFFERENT conversation) is not swept in. Plain classification, not a
    gate: the resume-time guard (``hermes_cli/kanban_resume_guard.py``) owns the decision
    and the dispatcher-owned exemption."""
    from tests._fixtures.persistence_sqlite.conversation._store.messages import _resume_lineage_ids
    lineage = _resume_lineage_ids(holder, session_id)
    if not lineage:
        return False
    rows = holder._read_all(
        f"SELECT 1 FROM sessions WHERE id IN ({_placeholders(lineage)}) "
        "AND (source = 'kanban' OR created_source = 'kanban') LIMIT 1",
        tuple(lineage))
    return bool(rows)