"""Shared session-listing helpers for CLI and gateway slash surfaces."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from agent.i18n import t
from utils import is_truthy_value

_LIST_WORDS = {"list", "ls", "browse"}
_SEARCH_WORDS = {"search", "find"}
SUBAGENT_SOURCE = "subagent"

# Interactive local user-chat sources that belong in top-level sidebar listings
# (Projects tree and Recents). An explicit allowlist keeps automated probes, test
# harnesses, and custom ``--source <label>`` runs (e.g. ``askeve-review-probe``,
# ``test``, ``scratch``) out of the human chat sidebar even when they are not
# archived or hidden.
INTERACTIVE_SIDEBAR_SOURCES: tuple[str, ...] = (
    "cli",
    "tui",
    "gui",
    "desktop",
    "local",
    "codex",
    "claude",
    "gateway",
)

# External messaging platform sources rendered in the Desktop Messaging section.
# Keep in sync with MESSAGING_SESSION_SOURCE_IDS in apps/desktop/src/lib/session-source.ts.
MESSAGING_SIDEBAR_SOURCES: tuple[str, ...] = (
    "telegram", "discord", "slack", "mattermost", "matrix", "signal", "whatsapp", "bluebubbles",
    "photon", "homeassistant", "email", "sms", "webhook", "api_server", "weixin", "wecom", "qqbot",
    "yuanbao", "dingtalk", "feishu",
)

# Built-in synthetic / probe / test / scratch / tool sources kept out of interactive
# sidebar and Projects-tree surfaces by default unless a profile explicitly opts them
# into ``sessions.interactive_sources``.
DEFAULT_SYNTHETIC_SIDEBAR_SOURCES: tuple[str, ...] = (
    "tool",
    "subagent",
    "acp",
    "test",
    "tests",
    "scratch",
    "probe",
    "smoke",
    "preflight",
    "peer-mail",
    "mr-preflight",
    "askeve-review-probe",
    "upkeep-dispatch",
    "task-dispatch",
    "security-followthrough",
)
_SYNTHETIC_SOURCE_EXACT: frozenset[str] = frozenset(DEFAULT_SYNTHETIC_SIDEBAR_SOURCES)
_SYNTHETIC_SOURCE_SUFFIXES: tuple[str, ...] = (
    "-probe", "_probe",
    "-test", "_test",
    "-smoke", "_smoke",
    "-scratch", "_scratch",
    "-preflight", "_preflight",
    "-dispatch", "_dispatch",
)
_SYNTHETIC_SOURCE_PREFIXES: tuple[str, ...] = (
    "test-", "test_",
    "probe-", "probe_",
    "smoke-", "smoke_",
    "scratch-", "scratch_",
)
AUTOMATED_ALL_SOURCES = "*"


class AutomatedSourcePolicy(list):
    """``sessions.automated_sources`` (the list itself) plus ``interactive`` = ``sessions.interactive_sources``."""

    def __init__(self, automated=(), interactive=()):
        super().__init__(automated)
        self.interactive: list[str] = list(interactive)

    def __bool__(self) -> bool:
        return bool(len(self) or self.interactive)


def is_synthetic_sidebar_source(source: Any) -> bool:
    """Whether *source* is a synthetic probe/test/scratch/tool/integration source that
    should stay out of interactive sidebar surfaces even without explicit config."""
    norm = str(source or "").strip().lower()
    if not norm:
        return False
    if norm in _SYNTHETIC_SOURCE_EXACT:
        return True
    return norm.endswith(_SYNTHETIC_SOURCE_SUFFIXES) or norm.startswith(_SYNTHETIC_SOURCE_PREFIXES)


def sidebar_recents_sources(
    policy: AutomatedSourcePolicy | None = None, *, include_subagents: bool = False,
) -> list[str]:
    """Allowed sources for the sidebar ``recents`` slice: canonical interactive surfaces,
    any extra sources explicitly opted into ``sessions.interactive_sources``, and
    ``subagent`` when ``sessions.show_subagents`` is enabled."""
    allowed = list(INTERACTIVE_SIDEBAR_SOURCES)
    seen = set(allowed)
    for extra in getattr(policy, "interactive", ()) or ():
        norm = str(extra or "").strip().lower()
        if norm and norm not in seen:
            allowed.append(norm)
            seen.add(norm)
    if include_subagents and SUBAGENT_SOURCE not in seen:
        allowed.append(SUBAGENT_SOURCE)
    return allowed


def _read_sessions_cfg(hermes_home: str | Path, *, raw: bool = False) -> dict[str, Any]:
    """Read the ``sessions`` section from *hermes_home*'s config under an explicit profile scope."""
    from agent.runtime_scope import bind_profile_scope
    from hermes_cli.config import load_config_readonly, read_raw_config_readonly

    reader = read_raw_config_readonly if raw else load_config_readonly
    try:
        with bind_profile_scope(hermes_home, hydrate_secrets=False):
            cfg = reader().get("sessions") or {}
    except (OSError, ValueError, TypeError, KeyError, RuntimeError):
        return {}
    return cfg if isinstance(cfg, dict) else {}


def sidebar_excluded_sources(hermes_home: str | Path) -> list[str]:
    """``sessions.sidebar_exclude_sources`` from *hermes_home*'s own config.yaml."""
    raw = _read_sessions_cfg(hermes_home).get("sidebar_exclude_sources")
    if isinstance(raw, str):
        raw = raw.split(",")
    if not isinstance(raw, (list, tuple)):
        return []
    return [str(s).strip() for s in raw if str(s).strip()]


def _sessions_source_list(
    hermes_home: str | Path, key: str | tuple[str, ...],
) -> list[str] | tuple[list[str], ...]:
    """Project one or several source lists from one readonly config revision."""
    sessions_cfg = _read_sessions_cfg(hermes_home)
    result = []
    keys = (key,) if isinstance(key, str) else key
    for source_key in keys:
        raw = sessions_cfg.get(source_key)
        if isinstance(raw, str):
            raw = raw.split(",")
        result.append([str(s).strip().lower() for s in raw if str(s).strip()]
                      if isinstance(raw, (list, tuple)) else [])
    return result[0] if isinstance(key, str) else tuple(result)


def _profile_sets_source_policy(hermes_home: str | Path) -> bool:
    """Whether *hermes_home*'s own config.yaml spells out ``sessions.automated_sources`` or
    ``sessions.interactive_sources`` explicitly."""
    sessions_cfg = _read_sessions_cfg(hermes_home, raw=True)
    return "automated_sources" in sessions_cfg or "interactive_sources" in sessions_cfg


def _store_profile_and_root(hermes_home: str | Path) -> tuple[str, Path]:
    from hermes_constants import named_profile_home

    named = named_profile_home(hermes_home)
    if named is not None:
        return named.name, named.parent.parent
    return "default", Path(hermes_home)


def automated_session_sources(hermes_home: str | Path) -> AutomatedSourcePolicy:
    """``sessions.automated_sources`` + ``sessions.interactive_sources`` from *hermes_home*'s own
    config.yaml, falling back to ``["*"]`` when root ``sessions.sidebar_profiles`` omits this profile."""
    automated, interactive, sidebar_profiles = _sessions_source_list(
        hermes_home, ("automated_sources", "interactive_sources", "sidebar_profiles"))
    policy = AutomatedSourcePolicy(automated, interactive)
    try:
        profile, root = _store_profile_and_root(hermes_home)
    except (OSError, ValueError, TypeError, ImportError):
        return policy
    if root != Path(hermes_home):
        sidebar_profiles = _sessions_source_list(root, "sidebar_profiles")
    if (sidebar_profiles and profile.lower() not in sidebar_profiles
            and not _profile_sets_source_policy(hermes_home)):
        return AutomatedSourcePolicy([AUTOMATED_ALL_SOURCES])
    return policy


def is_automated_source(source: Any, automated_sources: list[str] | None, *, created_source: Any = None) -> bool:
    """Whether a row with *source* is automated under *automated_sources*."""
    if not automated_sources:
        return False
    src = str(source or "").strip().lower()
    if AUTOMATED_ALL_SOURCES in automated_sources or (src and src in automated_sources):
        return True
    if src == "gui":
        src = "desktop"
    elif src == "local" and created_source in {"desktop", "cli", "tui", "acp"}:
        src = created_source
    automated = {"desktop" if value == "gui" else value for value in automated_sources}
    if src in automated:
        return True
    interactive = getattr(automated_sources, "interactive", None)
    allowed = {"desktop" if value == "gui" else value for value in (interactive or ())}
    return bool(allowed) and bool(src) and src not in allowed


def stamp_automated(
    rows: list[dict[str, Any]], hermes_home: str | Path | None = None, *,
    automated_sources: list[str] | None = None,
) -> list[dict[str, Any]]:
    """Set ``automated: bool`` on every row from its store's automated-source policy."""
    if automated_sources is None:
        automated_sources = automated_session_sources(hermes_home) if hermes_home is not None else []
    for row in rows:
        row["automated"] = is_automated_source(
            row.get("source"), automated_sources, created_source=row.get("created_source"))
    return rows


def automated_policy_key(policy: AutomatedSourcePolicy) -> tuple[tuple[str, ...], tuple[str, ...]]:
    return tuple(policy), tuple(policy.interactive)


def show_subagent_sessions(hermes_home: str | Path) -> bool:
    """``sessions.show_subagents`` from *hermes_home*'s own config.yaml. One ``serve`` lists many
    profiles' stores, so the store's home decides, never the process ``HERMES_HOME``. False when
    the config cannot be read (the listing keeps its default shape)."""
    from hermes_cli.config import load_config_readonly
    from hermes_constants import reset_hermes_home_override, set_hermes_home_override

    token = set_hermes_home_override(str(hermes_home))
    try:
        sessions_cfg = load_config_readonly().get("sessions") or {}
    except Exception:
        return False
    finally:
        reset_hermes_home_override(token)
    return isinstance(sessions_cfg, dict) and is_truthy_value(sessions_cfg.get("show_subagents"))


def subagent_listing_scope(
    hermes_home: str | Path, *, source: str | None = None, sources: list[str] | None = None,
    exclude_sources: list[str] | None = None,
) -> tuple[bool, list[str] | None]:
    """``(include_subagents, exclude_sources)`` for one human-facing session list (#97202).

    With ``sessions.show_subagents`` on, delegate runs join a list that is not scoped to named
    sources and either has no exclusions or excludes the ``subagent`` source itself (the desktop
    recents shape); that exclusion is dropped so the runs actually land. A slice that excludes
    other sources without ``subagent`` (the per-platform messaging lists) keeps its shape.
    """
    excluded = list(exclude_sources or [])
    if source or sources or (excluded and SUBAGENT_SOURCE not in excluded):
        return False, exclude_sources
    if not show_subagent_sessions(hermes_home):
        return False, exclude_sources
    return True, [s for s in excluded if s != SUBAGENT_SOURCE] or None


def parse_session_listing_parts(parts: list[str]) -> tuple[bool, bool, str, str | None]:
    """Parse `/resume` words into ``(include_all_sources, include_unnamed, target, search_query)``.

    ``all`` widens source scope, ``full`` keeps unnamed sessions, ``search``/``find`` makes the rest
    a query (``None`` = not requested, ``""`` = requested with no terms). Flags are honored only
    before the first positional word so titles containing "all" aren't misparsed; anything else is
    the target (a number from the listing, a session id or a title).
    """
    flags = {"all": False, "full": False}
    target_parts: list[str] = []
    for i, part in enumerate(parts):
        lower = part.strip().lower()
        if not target_parts:
            if lower in _LIST_WORDS:
                continue
            if lower in {"all", "--all", "full", "--full"}:
                flags[lower.lstrip("-")] = True
                continue
            if lower in _SEARCH_WORDS:
                return flags["all"], flags["full"], "", " ".join(parts[i + 1:]).strip()
        target_parts.append(part)
    return flags["all"], flags["full"], " ".join(target_parts).strip(), None


def query_session_listing(
    session_db: Any,
    *,
    source: str | None,
    session_key: str | None = None,
    current_session_id: str | None = None,
    include_current_session: bool = False,
    include_all_sources: bool = False,
    include_unnamed: bool = False,
    search_query: str | None = None,
    limit: int = 10,
    exclude_sources: list[str] | None = None,
    persistence: Any = None,
    order_by_last_active: bool = False,
) -> list[dict[str, Any]]:
    """Return session rows for interactive listing surfaces (shared CLI/gateway policy).

    Source-scoped unless global is requested; unnamed hidden unless a full listing is asked for;
    current session hidden unless requested (then marked ``is_current_session``); ``session_key``
    restricts gateway callers to one lane before the DB limit applies. With ``search_query`` rows
    are filtered by title/id in SQL, ordered by recent activity, and unnamed sessions stay visible
    since an id match may be the only handle; ``order_by_last_active`` ranks a browse by lineage
    activity too (the messaging picker, #114271). Rows are read through ``persistence`` (a storage
    interface handle) when given, else through ``session_db``.
    """
    search = (search_query or "").strip()
    if persistence is not None:
        from persistence.conversation.sessions import SessionOrder, SessionQuery, SessionWindow
        scoped = None if include_all_sources else source
        entries = persistence.sessions.list_sessions(SessionQuery(
            sources=(scoped,) if scoped else None,
            session_key=session_key,
            exclude_sources=tuple(exclude_sources or ()),
            search_text=search or None,
            order=SessionOrder.LAST_ACTIVE if search or order_by_last_active else SessionOrder.STARTED_AT,
        ), SessionWindow(limit=max(limit * 4, limit)))
        rows = [entry.as_list_row() for entry in entries]
    else:
        rows = session_db.list_sessions_rich(
            source=None if include_all_sources else source,
            session_key=session_key,
            exclude_sources=exclude_sources,
            limit=max(limit * 4, limit),
            search_query=search or None,
            order_by_last_active=bool(search) or order_by_last_active,
        )
    result: list[dict[str, Any]] = []
    for row in rows:
        is_current = bool(current_session_id and row.get("id") == current_session_id)
        if (is_current and not include_current_session) or (
            not include_unnamed and not row.get("title") and not search and not is_current
        ):
            continue
        result.append({**row, "is_current_session": True} if is_current else row)
        if len(result) >= limit:
            break
    return result


def format_gateway_session_listing(
    rows: list[dict[str, Any]],
    *,
    include_source: bool = False,
    title: str = "Sessions",
    notice: str | None = None,
    resume_command: str | None = "/resume",
) -> str:
    """Render a compact Markdown-ish session list for gateway messengers.

    Rows other than the current session are numbered in order and ``resume_command`` (``/resume``
    with the listing's ``all``/``full`` words) plus a number picks that row; ``None`` (a search,
    which numbers cannot re-run) offers titles and ids only. The current session is listed
    unnumbered. ``notice`` adds an explanatory line above the footer — e.g. when a requested scope widening
    (``all``) was declined, so the caller isn't left guessing why sessions are missing.
    """
    if not rows:
        return "\n".join([t("gateway.sessions.listing_empty"), *([notice] if notice else [])])
    lines = [f"📋 **{title}**", ""]
    numbered = 0
    for row in rows:
        current = bool(row.get("is_current_session"))
        numbered += not current
        marker = "•" if current else f"{numbered}."
        current_part = f" {t('gateway.sessions.listing_current')}" if current else ""
        preview = str(row.get("preview") or "")[:40]
        source = str(row.get("source") or "")
        source_part = f" `{source}`" if include_source and source else ""
        preview_part = f" — _{preview}_" if preview else ""
        lines.append(
            f"{marker} **{row.get('title') or '—'}**{current_part}{source_part}"
            f" — `{row.get('id') or ''}`{preview_part}"
        )
    return "\n".join([
        *lines, "", *([notice] if notice else []),
        t("gateway.sessions.listing_footer_pick", command=resume_command) if resume_command
        else t("gateway.sessions.listing_footer_ids"),
        t("gateway.sessions.listing_footer_more"),
    ])
