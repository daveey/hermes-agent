"""Stdlib-only Aurora control-plane env-file reader and URL/token resolver.

Shared by ``hermes_cli.aurora_kanban``, ``hermes_cli.control_plane``,
``hermes_cli.aurora_sessions``, and ``agent.class_routing.state`` so
``aurora-cp.env`` parsing, mtime caching, pytest isolation guards, and
URL/token alias lookup have one canonical implementation.
"""
from __future__ import annotations

import os
from collections.abc import Mapping, Sequence
from pathlib import Path

from hermes_cli import aurora_pytest_guard as _pytest_guard

DEFAULT_CP_URL = "http://127.0.0.1:8780"
URL_ENV_KEYS = ("HERMES_CONTROL_PLANE_URL", "HERMES_AURORA_CP_URL")
AURORA_URL_ENV_KEYS = ("HERMES_AURORA_CP_URL", "HERMES_CONTROL_PLANE_URL")
TOKEN_ENV_KEYS = ("HERMES_CONTROL_PLANE_TOKEN", "HERMES_CP_API_TOKEN", "HERMES_AURORA_CP_TOKEN")
AURORA_TOKEN_ENV_KEYS = ("HERMES_CP_API_TOKEN", "HERMES_AURORA_CP_TOKEN", "HERMES_CONTROL_PLANE_TOKEN")
PRIMARY_TOKEN_ENV_KEYS = ("HERMES_AURORA_CP_TOKEN", "HERMES_CP_API_TOKEN", "HERMES_CONTROL_PLANE_TOKEN")
TRUTHY = frozenset({"1", "true", "yes", "on"})
FALSY = frozenset({"0", "false", "no", "off"})

# Shared mtime_ns-keyed env-file cache. Re-exported as ``_ENV_FILE_CACHE`` on
# ``aurora_kanban`` and ``agent.class_routing.state`` so test ``.clear()`` calls
# invalidate the single backing store.
_ENV_FILE_CACHE: dict[str, tuple[int, dict[str, str]]] = {}


def _parse_dotenv_stdlib(text: str, *, allow_empty: bool = False) -> dict[str, str]:
    """Pure-stdlib dotenv parser supporting ``export ``, quotes, and unquoted ``#`` comments."""
    parsed: dict[str, str] = {}
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        if line.startswith("export") and len(line) > 6 and line[6].isspace():
            line = line[6:].lstrip()
        k, v = line.split("=", 1)
        k = k.strip()
        if not k:
            continue
        v = v.strip()
        if len(v) >= 2 and v[0] in ("'", '"'):
            quote = v[0]
            end = -1
            escaped = False
            for idx in range(1, len(v)):
                ch = v[idx]
                if escaped:
                    escaped = False
                elif quote == '"' and ch == "\\":
                    escaped = True
                elif ch == quote:
                    end = idx
                    break
            if end != -1:
                v = v[1:end]
        else:
            for idx, ch in enumerate(v):
                if ch == "#" and (idx == 0 or v[idx - 1].isspace()):
                    v = v[:idx].rstrip()
                    break
        if v or allow_empty:
            parsed[k] = v
    return parsed


def read_dotenv_file(path: Path, *, allow_empty: bool = False) -> dict[str, str]:
    """Parse a dotenv file (``export``, quotes, comments) cached by ``st_mtime_ns``."""
    key = f"dotenv:{int(allow_empty)}:{path}"
    try:
        st = path.stat()
    except OSError:
        _ENV_FILE_CACHE.pop(key, None)
        return {}
    cached = _ENV_FILE_CACHE.get(key)
    if cached is not None and cached[0] == st.st_mtime_ns:
        return cached[1]
    try:
        text = path.read_text(encoding="utf-8-sig")
    except OSError:
        return {}
    parsed: dict[str, str] | None = None
    try:
        import io
        from dotenv.main import DotEnv
        parsed = {
            k: v
            for k, v in DotEnv(dotenv_path=None, stream=io.StringIO(text), interpolate=False).parse()
            if k and v is not None and (v or allow_empty)
        }
    except (ImportError, AttributeError):
        parsed = None
    if parsed is None:
        parsed = _parse_dotenv_stdlib(text, allow_empty=allow_empty)
    _ENV_FILE_CACHE[key] = (st.st_mtime_ns, parsed)
    return parsed


def read_env_file(path: Path) -> dict[str, str]:
    """Parse a ``KEY=VALUE`` env file (cached by ``st_mtime_ns``; returns ``{}`` on OSError)."""
    key = str(path)
    try:
        st = path.stat()
    except OSError:
        _ENV_FILE_CACHE.pop(key, None)
        return {}
    cached = _ENV_FILE_CACHE.get(key)
    if cached is not None and cached[0] == st.st_mtime_ns:
        return cached[1]
    parsed: dict[str, str] = {}
    try:
        with path.open("r", encoding="utf-8-sig") as fh:
            for raw_line in fh:
                line = raw_line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                k, v = line.split("=", 1)
                k = k.strip()
                v = v.strip().strip("'\"")
                if k and v:
                    parsed[k] = v
    except OSError:
        return {}
    _ENV_FILE_CACHE[key] = (st.st_mtime_ns, parsed)
    return parsed


def load_profile_aurora_env(home: Path, filename: str = "aurora-cp.env", *, allow_empty: bool = False) -> dict[str, str]:
    """Read ``<home>/<filename>`` for a bound profile, guarding real ``~/.hermes`` under pytest."""
    if not _pytest_guard.allow_profile_env_file(home, filename):
        return {}
    return read_dotenv_file(home / filename, allow_empty=allow_empty)


def retired_store_enabled(flag: str, sources: Sequence[Mapping[str, str]]) -> bool:
    """Select retired stores without widening the session PRIMARY boundary.

    A subsystem declaration overrides URL activation. Legacy PRIMARY=1 remains
    supported, but PRIMARY=0 only opts out of the session backend. Selection is
    configuration-only; the transport still enforces the pytest live-CP guard.
    """
    for source in sources:
        if flag in source:
            declaration = source[flag].strip().lower()
            if declaration not in TRUTHY | FALSY:
                from persistence.core.errors import StoreUnavailable

                raise StoreUnavailable(f"invalid {flag} declaration")
            return declaration in TRUTHY
    return bool(resolve_cp_url(sources=sources, keys=AURORA_URL_ENV_KEYS)) or (
        first_nonempty(("HERMES_AURORA_PRIMARY",), *sources).lower() in TRUTHY
    )


def is_aurora_kanban_home(home: Path) -> bool:
    """True when *home* uses Aurora Kanban instead of frozen local ``kanban.db``."""
    homes = (home, home.parents[1]) if home.parent.name == "profiles" else (home,)
    file_vals = (
        load_profile_aurora_env(h, fn).get("HERMES_AURORA_KANBAN")
        for h in homes
        for fn in (".env", "aurora-cp.env")
    )
    for raw in (os.environ.get("HERMES_AURORA_KANBAN"), *file_vals):
        norm = str(raw or "").strip().lower()
        if norm in TRUTHY:
            return True
        if norm in FALSY:
            return False
    return False


def resolve_local_cp_env_token(
    url: str,
    *,
    home_raw: str = "",
    keys: Sequence[str] = ("HERMES_AURORA_CP_TOKEN", "HERMES_CP_API_TOKEN"),
) -> str:
    """Fallback-read CP token from ``aurora-cp.env`` for loopback CP URLs."""
    if not _pytest_guard.is_loopback_url(url):
        return ""
    for path in _pytest_guard.cp_env_token_candidates(home_raw):
        parsed = read_env_file(Path(path))
        token = first_nonempty(keys, parsed)
        if token:
            return token
    return ""


def load_aurora_env_file(
    raw_home: str | None = None,
    *,
    default_home: Path | None = None,
) -> dict[str, str]:
    """Read ``<HERMES_HOME>/aurora-cp.env`` if present, honoring the pytest live-Aurora guard."""
    default = (
        default_home
        if default_home is not None
        else (Path.home() / ".hermes")  # health: allow HX001 -- standalone stdlib fallback when HERMES_HOME is unset
    )
    raw = (os.environ.get("HERMES_HOME") or "").strip() if raw_home is None else raw_home.strip()
    if _pytest_guard.pytest_live_aurora_blocked():
        if not _pytest_guard.env_files_allowed_under_pytest(raw, default, filenames=("aurora-cp.env",)):
            return {}
        env_path = Path(os.path.abspath(os.path.expanduser(raw))) / "aurora-cp.env"
    else:
        env_path = Path(raw or str(default)).expanduser() / "aurora-cp.env"
    return read_env_file(env_path)


def first_nonempty(keys: Sequence[str], *sources: Mapping[str, str]) -> str:
    """Return the first non-empty stripped value for any key in *keys* across *sources*."""
    for src in sources:
        for k in keys:
            val = src.get(k)
            if val is not None:
                text = str(val).strip()
                if text:
                    return text
    return ""


def env_lookup(
    keys: Sequence[str],
    env: Mapping[str, str] | None = None,
    *,
    read_file: bool = True,
) -> str:
    """Look up the first non-empty value for *keys* in *env* (or ``os.environ`` + ``aurora-cp.env``)."""
    if env is not None:
        return first_nonempty(keys, env)
    if read_file:
        return first_nonempty(keys, os.environ, load_aurora_env_file())
    return first_nonempty(keys, os.environ)


def resolve_cp_url(
    env: Mapping[str, str] | None = None,
    *,
    keys: Sequence[str] = URL_ENV_KEYS,
    sources: Sequence[Mapping[str, str]] | None = None,
    read_file: bool = True,
    default: str = "",
) -> str:
    """Resolve the Aurora control-plane base URL without a trailing slash."""
    raw = first_nonempty(keys, *sources) if sources is not None else env_lookup(keys, env, read_file=read_file)
    return (raw or default).rstrip("/")


def resolve_cp_token(
    env: Mapping[str, str] | None = None,
    *,
    keys: Sequence[str] = TOKEN_ENV_KEYS,
    sources: Sequence[Mapping[str, str]] | None = None,
    read_file: bool = True,
) -> str | None:
    """Resolve the optional Bearer API token for Aurora control-plane calls."""
    tok = first_nonempty(keys, *sources) if sources is not None else env_lookup(keys, env, read_file=read_file)
    return tok or None
