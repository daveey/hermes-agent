"""Pure review policy for already repository-scoped Hermes changes.

This does not authorize shipping: automated still requires CI and a diff check.
Mandatory full independent exact-head review is restricted strictly to high-risk
boundaries (security/auth, money/spend, DB schema/cutover/migrations, live
deploy/infra/CI) plus review/merge policy and checkout guards.
Callers must supply complete, trusted Git patches, not truncated API previews.
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from pathlib import PurePosixPath


# High-risk boundaries (+ review/merge policy & checkout guard self-protection).
# Applied before routine allowlisting, including to tests of these boundaries.
_SECURITY_AUTH = re.compile(
    r"(?:^|[/_.-])(?:security|auth|authn|authz|oauth|kms|vault|rbac|acl|jwt|tls|ssl|csrf|"
    r"passwd|keychain|keyring|privkey)(?:[/_.-]|$)|"
    r"authenticat|authoriz|credential|secret|password|crypto|cipher|encrypt|decrypt|"
    r"signing|signer|signature|permission|token.?broker|api.?key|private.?key|access.?control|"
    r"(?:auth|access|refresh|bearer|api|secret|csrf|session|id|oauth)[_.-]?token",
    re.IGNORECASE,
)

_MONEY_SPEND = re.compile(
    r"(?:^|[/_.-])(?:money|spend|spending|bill|billing|budget|cost|costs|pricing|price|"
    r"payment|payments|quota|quotas|rental|rentals|invoice|invoices|stripe|paywall)(?:[/_.-]|$)|"
    r"compute.?rental|gpu.?rental|spend.?limit|cost.?track|bill(?:ing|able)",
    re.IGNORECASE,
)

_DB_SCHEMA_PATH = re.compile(
    r"(?:^|/)(?:sql|migrations|alembic)/|\.sql$|"
    r"schema|migration|cutover",
    re.IGNORECASE,
)

_HERMES_STATE_PY = re.compile(r"(?:^|/)hermes_state[^/]*\.py$", re.IGNORECASE)

_SQL_DDL = re.compile(
    r"\b(?:CREATE|ALTER|DROP)\s+(?:OR\s+REPLACE\s+)?(?:UNIQUE\s+|TEMP(?:ORARY)?\s+)?"
    r"(?:TABLE|INDEX|VIEW|TRIGGER|SCHEMA|SEQUENCE|TYPE|EXTENSION|DATABASE|FUNCTION|PROCEDURE)\b|"
    r"\bALTER\s+TABLE\b|\bADD\s+COLUMN\b|\bDROP\s+COLUMN\b|\bRENAME\s+(?:TO|COLUMN)\b|"
    r"\bSCHEMA_VERSION\b|\bMIGRATION_VERSION\b",
    re.IGNORECASE,
)

_DEPLOY_INFRA_CI = re.compile(
    r"^\.github/(?:workflows|actions)/|"
    r"(?:^|/)(?:scripts/ci|hosts|deploy|infra|terraform|docker|systemd|launchd)/|"
    r"(?:^|/)Dockerfile(?:[._-].*)?$|"
    r"(?:^|/)(?:docker-)?compose[^/]*\.ya?ml$|"
    r"\.(?:tf|tfvars|service|timer|plist)$|"
    r"hermes[-_]sync|"
    r"(?:^|/)hermes_cli/update(?:_[^/]*)?\.py$|"
    r"(?:^|/)tests/hermes_cli/test_update(?:_[^/]*)?\.py$",
    re.IGNORECASE,
)

_POLICY_AND_GUARDS = re.compile(
    r"kanban[_-]selfwork[_-](?:risk|sampling)|"
    r"ship[_-]only[_-]guard|"
    r"push[_-]guard|"
    r"live[_-]checkout[_-]guard|"
    r"hermes[_-]core[_-]wt[_-]land|"
    r"(?:^|/)lefthook\.ya?ml$",
    re.IGNORECASE,
)

_PATH_BOUNDARIES: tuple[tuple[re.Pattern[str], str], ...] = (
    (_SECURITY_AUTH, "security, auth, secrets, crypto, signing, or permissions boundary"),
    (_MONEY_SPEND, "money, spend, billing, budget, cost, pricing, quota, or compute rental boundary"),
    (_DB_SCHEMA_PATH, "DB schema, migration, cutover, or SQL DDL boundary"),
    (_DEPLOY_INFRA_CI, "live-deploy, infra, CI workflow, or updater boundary"),
    (_POLICY_AND_GUARDS, "review/merge policy or checkout guard boundary"),
)

_HUNK = re.compile(r"@@ -([0-9]{1,9})(?:,([0-9]{1,9}))? \+([0-9]{1,9})(?:,([0-9]{1,9}))? @@(?: .*)?")
_DOC_SUFFIXES = frozenset({".md", ".mdx", ".rst", ".txt"})
_UI_PREFIXES = ("apps/desktop/", "web/", "desktop-plugins/", "ui-tui/", "apps/shared/")


def _valid_path(path):
    return (
        isinstance(path, str) and bool(path) and not path.startswith("/")
        and all(ord(char) >= 32 and ord(char) != 127 for char in path)
        and "\\" not in path and all(part not in {"", ".", ".."} for part in path.split("/"))
    )


def _patch_hunks(patch, path):
    """Validate a single-file unified patch; reject unfamiliar Git metadata."""
    if not isinstance(patch, str) or not patch or "\x00" in patch or not patch.endswith("\n"):
        return None
    lines = patch.splitlines(keepends=True)
    index = 0
    # Only ordinary regular-file modes are understood. No executable/symlink modes.
    prefixes = (
        f"diff --git a/{path} b/{path}\n",
        "new file mode 100644\n", "deleted file mode 100644\n",
    )
    while index < len(lines):
        line = lines[index]
        if line in prefixes or re.fullmatch(r"index [0-9a-f]+\.\.[0-9a-f]+(?: 100644)?\n", line):
            index += 1
        else:
            break
    if index < len(lines) and lines[index].startswith("--- "):
        if lines[index].rstrip("\n") not in {f"--- a/{path}", "--- /dev/null"}:
            return None
        index += 1
        if index >= len(lines) or lines[index].rstrip("\n") not in {f"+++ b/{path}", "+++ /dev/null"}:
            return None
        index += 1
    hunks = []
    old_end = new_end = 0
    changed = False
    while index < len(lines):
        match = _HUNK.fullmatch(lines[index].rstrip("\n"))
        if not match:
            return None
        old_start, old_count, new_start, new_count = (
            int(value) if value is not None else 1 for value in match.groups()
        )
        if (old_start < old_end or new_start < new_end
                or (old_start == 0 and old_count != 0) or (new_start == 0 and new_count != 0)):
            return None
        index += 1
        old, new, edits = [], [], []
        while index < len(lines) and not lines[index].startswith("@@ "):
            line = lines[index]
            if line == "\\ No newline at end of file\n":
                # Conservatively refuse rather than guess which side it modifies.
                return None
            if not line or line[0] not in " +-":
                return None
            prefix, text = line[0], line[1:]
            if prefix in " -":
                old.append(text)
            if prefix in " +":
                new.append(text)
            if prefix != " ":
                edits.append((prefix, text))
                changed = True
            index += 1
        if len(old) != old_count or len(new) != new_count:
            return None
        old_end, new_end = old_start + old_count, new_start + new_count
        hunks.append((old_start, new_start, old, new, edits))
    return hunks if hunks and changed else None


def _boundary_reason(path: str) -> str | None:
    for pattern, reason in _PATH_BOUNDARIES:
        if pattern.search(path):
            return reason
    return None


def _has_sql_ddl(hunks) -> bool:
    for _, _, _, _, edits in hunks:
        for _, text in edits:
            if _SQL_DDL.search(text):
                return True
    return False


def _routine_reason(path_str: str) -> str:
    path = PurePosixPath(path_str)
    if path_str.startswith(("tests/", "tests-js/")):
        return "ordinary test-only change"
    if path.suffix.lower() in _DOC_SUFFIXES or path_str.startswith(("docs/", "website/docs/")):
        return "ordinary documentation change"
    if path_str.startswith(_UI_PREFIXES):
        return "ordinary UI change"
    return "ordinary routine change"


def _change_reason(change):
    if not isinstance(change, dict) or not {"old_path", "new_path", "status", "patch", "binary"} <= change.keys():
        return "missing or malformed change metadata", False
    if change["binary"] is not False:
        return "binary or unknown file kind", False
    if change["status"] not in ("M", "A", "D"):
        return "unknown status or rename requires full review", False
    old, new = change["old_path"], change["new_path"]
    if change["status"] == "A" and old is None:
        old = new
    if change["status"] == "D" and new is None:
        new = old
    if not _valid_path(old) or not _valid_path(new):
        return "invalid repository-relative path", False
    if old != new:
        return "path change requires full review", False
    boundary = _boundary_reason(old)
    if boundary is not None:
        return boundary, False
    hunks = _patch_hunks(change["patch"], old)
    if hunks is None:
        return "missing, malformed or unsafe patch", False
    if _HERMES_STATE_PY.search(old) and _has_sql_ddl(hunks):
        return "DB schema, migration, cutover, or SQL DDL boundary", False
    return _routine_reason(old), True


def classify_diff(changes):
    """Return a fail-closed tier without I/O, mutation or patch/secret disclosure.

    Empty input is not evidence of a safe diff. Renames are deliberately all full,
    even within a tier. Only trusted complete patches can establish file modes;
    callers must never omit Git mode metadata or substitute API patch previews.
    """
    if not isinstance(changes, Sequence) or isinstance(changes, (str, bytes)) or not changes:
        return {"risk": "full", "reasons": ["missing or malformed change sequence"]}
    results = [_change_reason(change) for change in changes]
    return {
        "risk": "automated" if all(allowed for _, allowed in results) else "full",
        "reasons": list(dict.fromkeys(reason for reason, _ in results)),
    }


def requires_full_check(changes):
    """High-risk boundaries and invalid/incomplete evidence always require a full check.

    Ordinary routine bug fixes, UI tweaks, tests, and docs may be sampled.
    Reuse the same complete-patch validation rather than trust a title.
    """
    return classify_diff(changes)["risk"] != "automated"
