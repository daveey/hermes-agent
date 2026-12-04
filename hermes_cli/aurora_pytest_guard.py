"""Pytest guard preventing live Aurora Control Plane calls and ~/.hermes env-file fallbacks."""

from __future__ import annotations

import logging
import os
from collections.abc import Mapping
from pathlib import Path
from urllib.parse import urlparse

logger = logging.getLogger(__name__)

_TRUTHY = frozenset({"1", "true", "yes", "on"})


def pytest_live_aurora_blocked(env: Mapping[str, str] | None = None) -> bool:
    """Return True inside pytest (or a pytest child process) unless ``HERMES_AURORA_ALLOW_IN_PYTEST=1``."""
    src = os.environ if env is None else env
    allow = str(src.get("HERMES_AURORA_ALLOW_IN_PYTEST") or "").strip().lower()  # health: allow HX002 -- test-only escape hatch for live Aurora CP calls
    if allow in _TRUTHY:
        return False
    if src.get("PYTEST_CURRENT_TEST") or src.get("PYTEST_VERSION") or src.get("HERMES_TEST_ISOLATION"):
        return True
    if env is not None:
        return False
    try:
        from hermes_state_guard import _has_pytest_ancestor
        return bool(_has_pytest_ancestor())
    except (ImportError, OSError, RuntimeError):
        logger.debug("Failed to probe pytest ancestry for Aurora guard", exc_info=True)
        return False


def is_loopback_url(url: str) -> bool:
    """Return True when *url* targets localhost / loopback."""
    u = (url or "").lower()
    return (
        u.startswith("http://127.0.0.1")
        or u.startswith("http://localhost")
        or u.startswith("http://[::1]")
        or u.startswith("https://127.0.0.1")
        or u.startswith("https://localhost")
    )


def real_account_hermes_root() -> Path | None:
    """Return the real OS user's ``~/.hermes`` (ignoring ``Path.home`` monkeypatches in tests)."""
    try:
        from hermes_state_guard import _account_hermes_root
        acct = _account_hermes_root()
        if acct is not None:
            return acct
    except (ImportError, OSError, KeyError, RuntimeError):
        logger.debug("Failed to probe account Hermes root via hermes_state_guard", exc_info=True)
    try:
        import pwd
        get_uid = getattr(os, "getuid", None)
        if get_uid is None:
            return None
        return (Path(pwd.getpwuid(get_uid()).pw_dir) / ".hermes").resolve()
    except (ImportError, KeyError, OSError):
        return None


def allow_profile_env_file(home: Path, filename: str = "aurora-cp.env") -> bool:
    """Return True when *home*/*filename* may be read under pytest (never real ``~/.hermes``)."""
    if not pytest_live_aurora_blocked():
        return True
    acct = real_account_hermes_root()
    if acct is None:
        return True
    env_path = home / filename
    try:
        if home.resolve() == acct or (env_path.exists() and env_path.resolve() == (acct / filename)):
            return False
    except OSError:
        return False
    return True


def is_live_control_plane_url(base_url: str) -> bool:
    """Return True when *base_url* targets the live production CP (port 8780, non-loopback, or malformed)."""
    try:
        parsed = urlparse(base_url)
        host = (parsed.hostname or "").strip().lower()
        port = parsed.port
    except ValueError:
        return True
    if not host or host not in ("127.0.0.1", "localhost", "::1"):
        return True
    return port in (None, 8780)


def protected_default_hermes_roots(default_home: Path | None = None) -> list[Path]:
    """Return default ~/.hermes roots that pytest must never fall back to for live CP env/tokens."""
    roots: list[Path] = []
    base = default_home if default_home is not None else (Path.home() / ".hermes")  # health: allow HX001 -- default Hermes root guard inside pytest
    abs_p = Path(os.path.abspath(str(base)))
    roots.append(abs_p)
    try:
        res_p = abs_p.resolve()
        if res_p not in roots:
            roots.append(res_p)
    except OSError:
        logger.debug("Failed to resolve default Hermes root for Aurora guard", exc_info=True)
    try:
        from hermes_state_guard import _account_hermes_root
        acct = _account_hermes_root()
        if acct is not None and acct not in roots:
            roots.append(acct)
    except (ImportError, OSError, KeyError, RuntimeError):
        logger.debug("Failed to resolve OS account Hermes root for Aurora guard", exc_info=True)
    return roots


def env_files_allowed_under_pytest(
    raw_home: str,
    default_home: Path | None = None,
    filenames: tuple[str, ...] = (".env", "aurora-cp.env"),
) -> bool:
    """Return True when *raw_home* is an isolated non-default dir whose env files do not alias ~/.hermes."""
    if not raw_home:
        return False
    protected = protected_default_hermes_roots(default_home)
    raw_abs = Path(os.path.abspath(os.path.expanduser(raw_home)))
    if raw_abs in protected:
        return False
    try:
        if raw_abs.resolve() in protected:
            return False
        for fname in filenames:
            cand = raw_abs / fname
            if cand.exists() and any(cand.resolve() == (r / fname) for r in protected):
                return False
    except OSError:
        return False
    return True


def live_cp_refusal_message(target: str, *, include_client_hint: bool = False) -> str | None:
    """Return a refusal error message if *target* is a live CP URL inside pytest, else None."""
    if not (pytest_live_aurora_blocked() and is_live_control_plane_url(target)):
        return None
    if include_client_hint:
        return (
            f"Refusing live Aurora Control Plane call ({target}) inside pytest. "
            "Inject a test client via set_http_client_for_tests(), bind a test server on an "
            "ephemeral loopback port, unset HERMES_AURORA_PRIMARY/HERMES_AURORA_SESSIONS, "
            "or set HERMES_AURORA_ALLOW_IN_PYTEST=1."
        )
    return (
        f"Refusing live Aurora Control Plane call ({target}) inside pytest. "
        "Bind a test server on an ephemeral loopback port or set HERMES_AURORA_ALLOW_IN_PYTEST=1."
    )


def cp_env_token_candidates(home_raw: str) -> list[str]:
    """Return candidate ``aurora-cp.env`` paths, blocking ~/.hermes fallback inside pytest."""
    if pytest_live_aurora_blocked():
        if not env_files_allowed_under_pytest(home_raw, filenames=("aurora-cp.env",)):
            return []
        return [str(Path(os.path.abspath(os.path.expanduser(home_raw))) / "aurora-cp.env")]
    candidates: list[str] = []
    if home_raw:
        candidates.append(os.path.join(home_raw, "aurora-cp.env"))
    default_env = os.path.join(os.path.expanduser("~"), ".hermes", "aurora-cp.env")
    if default_env not in candidates:
        candidates.append(default_env)
    return candidates
