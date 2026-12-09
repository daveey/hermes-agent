"""Conservative member recall: only explicitly sender-owned, private messaging sessions.

Do not infer ownership from a lineage or the first participant in a shared thread. Legacy
rows without a full origin are deliberately not readable by members. Owner recall is unchanged.
"""
import json

from gateway.session_context import current_sender_authority
from persistence.conversation.sessions import RecentBrowseQuery
from tools.registry import tool_error


def owns_session(meta, authority) -> bool:
    origin = meta.origin if meta is not None else None
    if not isinstance(origin, dict) or not authority.user_id:
        return False
    return (meta.source == authority.platform
            and meta.user_id == authority.user_id
            and origin.get("user_id") == authority.user_id
            and origin.get("platform") == authority.platform
            and origin.get("chat_type") == "dm"
            and not origin.get("shared_session")
            and str(origin.get("scope_id") or "") == authority.scope_id
            and (meta.transport_profile == authority.transport_profile
                 or (meta.transport_profile is None and authority.standalone_transport)))


def search(persistence, *, query, session_id, around_message_id, window, limit, role_filter, sort,
           after, before, exclude_session_ids, profile) -> str:
    """No lineage expansion, title shortcut, or foreign-anchor redirection on the member path."""
    from tools import session_search_tool as recall  # health: allow PLC0415 -- registered recall helpers are available only after tool discovery completes
    authority = current_sender_authority()
    sid = session_id.strip() if isinstance(session_id, str) else ""
    if sid and not owns_session(persistence.sessions.get(sid), authority):
        return tool_error("Session not found in your sender-owned history.", success=False)
    if sid and around_message_id is not None:
        state = persistence.messages.message_storage_state(around_message_id)
        if state is None or state.session_id != sid:
            return tool_error("Message not found in this session.", success=False)
        return recall._scroll(persistence, sid, around_message_id, window, None)
    has_query = isinstance(query, str) and bool(query.strip())
    if sid and not has_query:
        return recall._read_session(persistence, sid, link_profile=profile)
    count = recall._clamp_int(limit, 3 if has_query else 10, 1, 10)
    if has_query:
        roles = [r.strip() for r in role_filter.split(",") if r.strip()] if isinstance(role_filter, str) else None
        hits = recall._search_rows(persistence, query.strip(), roles, recall._DISCOVER_SCAN_LIMIT,
                                   sort if sort in ("newest", "oldest") else None,
                                   recall._parse_iso_bound(after), recall._parse_iso_bound(before),
                                   **({"session_ids": [sid]} if sid else {}))
        excluded = recall._normalize_exclude_session_ids(exclude_session_ids)
        results = [{"session_id": hit.session_id, "match_message_id": hit.message_id,
                    "snippet": recall.redact_derived_text(hit.snippet),
                    "link": recall._session_link(hit.session_id, profile)}
                   for hit in hits if hit.session_id not in excluded
                   and owns_session(persistence.sessions.get(hit.session_id), authority)][:count]
        mode = "search"
    else:
        rows = persistence.sessions.list_recent_sessions(RecentBrowseQuery(limit=100, timeout_seconds=3.0))
        # Browse can project a compression tip onto a root. Display only the metadata
        # we actually authorized, never a projected title from an unchecked descendant.
        owned = [meta for row in rows if owns_session(meta := persistence.sessions.get(row.session_id), authority)]
        results = [{"session_id": meta.session_id, "title": recall.redact_derived_text(meta.title),
                    "link": recall._session_link(meta.session_id, profile)} for meta in owned][:count]
        mode = "browse"
    return json.dumps({"success": True, "mode": mode, "results": results, "count": len(results),
                       "message": "Member recall is limited to verified sender-owned private sessions; shared and legacy-unbound history is excluded."})
