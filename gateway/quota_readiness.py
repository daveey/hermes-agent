"""Optional physical-home quota retirement promise, enforced before gateway work.

The operator arms the state helper's independent promise before legacy exit.
This is not a backend selector or a quota enforcement-policy change. Raw Mac
launch jobs, automatic respawns and quota-wrapped Linux children all converge
on this gate. A loaded original gateway is intentionally unaffected.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import stat
import subprocess
import sys


class QuotaReadinessRefusal(RuntimeError):
    """An armed physical-home promise cannot currently prove CP-only readiness."""


def installed_readiness_helper(root: Path) -> Path:
    """Regular home helper or the normal Linux content-addressed publication."""
    helper = root / 'bin/github_quota.py'
    info = helper.lstat()
    uid = getattr(os, 'getuid', None)
    if uid is None or info.st_uid != uid():
        raise QuotaReadinessRefusal('quota helper custody requires owning POSIX identity')
    if stat.S_ISLNK(info.st_mode):
        base = Path.home() / '.local/lib/hermes-github-quota'
        target = helper.resolve(strict=True)
        digest = target.parent.name
        if (sys.platform != 'linux' or target.name != 'github_quota.py'
                or len(digest) != 64 or any(c not in '0123456789abcdef' for c in digest)
                or base.is_symlink() or target.parent.parent != base
                or base.stat().st_uid != uid()):
            raise QuotaReadinessRefusal('quota helper is not the installed Linux bundle')
        directory = target.parent.lstat()
        if (not stat.S_ISDIR(directory.st_mode) or directory.st_uid != uid()
                or directory.st_mode & 0o022):
            raise QuotaReadinessRefusal('quota bundle directory custody mismatch')
        # A bundle main lazily imports this sibling; attest both physical files
        # before execution, not the symlink spelling or basename alone.
        for name in ('github_quota.py', 'quota_retirement.py'):
            member = target.parent / name
            item = member.lstat()
            if (not stat.S_ISREG(item.st_mode) or item.st_uid != uid()
                    or item.st_nlink != 1 or item.st_mode & 0o022):
                raise QuotaReadinessRefusal('quota bundle member custody mismatch')
        helper, info = target, target.lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        raise QuotaReadinessRefusal('quota readiness helper custody mismatch')
    return helper


def _helper_failure_detail(result: subprocess.CompletedProcess[str]) -> str:
    # Only failures need the support redactor; keep unarmed/successful startup
    # free of its import closure. Never truncate before redaction: that could
    # remove a credential's identifying prefix while retaining its secret tail.
    from hermes_cli.debug_redaction import redact_debug_support_text

    redacted = redact_debug_support_text(result.stderr)
    printable = ''.join(char if char.isprintable() else ' ' for char in redacted)
    tail = printable.encode('utf-8')[-2048:].decode('utf-8', 'ignore')
    return (f'exit_code={result.returncode} stdout_chars={len(result.stdout)} '
            f'stdout_bytes={len(result.stdout.encode("utf-8"))} '
            f'stderr_bytes={len(result.stderr.encode("utf-8"))} stderr_tail={tail}')


def enforce_quota_readiness() -> dict | None:
    # Gateway HERMES_HOME may be .bb-hermes or a profile. Quota supervisors use
    # the account's physical ~/.hermes ledger, not that runtime configuration.
    root = (Path.home() / '.hermes').resolve()  # health: allow HX001 -- quota home is account-wide, not the gateway profile
    source = root / 'logs/github-quota/audit.sqlite'
    promise = root / 'github-quota-cp-required.json'
    intent = Path(str(source) + '.exclusive-intent.json')
    try:
        # lstat preserves broken-symlink/unreadable refusal. An absent promise
        # is the unchanged legacy launch behavior, not a readiness claim.
        armed = False
        for candidate in (promise, intent):
            try:
                candidate.lstat()
            except FileNotFoundError:
                continue
            armed = True
        if not armed:
            return None
        helper = installed_readiness_helper(root)
        # Stdlib-only state helper: no runtime bootstrap/install, inherited site
        # hooks, service controls, user/GitHub credential vend, or SQLite read.
        result = subprocess.run(
            [sys.executable, '-I', '-S', '-B', str(helper), '--gateway-readiness'],
            capture_output=True, text=True, encoding='utf-8', timeout=20,
            stdin=subprocess.DEVNULL, check=False,
        )
        if result.returncode != 0 or len(result.stdout) > 131072:
            raise QuotaReadinessRefusal('quota CP-only readiness unavailable: ' + _helper_failure_detail(result))
        proof = json.loads(result.stdout)
        if (not isinstance(proof, dict) or type(proof.get('version')) is not int
                or proof['version'] != 1 or proof.get('backend') != 'aurora'
                or proof.get('home') != str(root) or proof.get('path') != str(source)
                or proof.get('cp_read_verified') is not True):
            raise QuotaReadinessRefusal('quota readiness proof mismatch')
        # The helper validates full v3 identity, immutable custody, readiness and
        # the actual authority-bound CP read. Do not reinterpret audit_only.
        return proof
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        raise QuotaReadinessRefusal('quota CP-only startup gate unavailable') from exc
