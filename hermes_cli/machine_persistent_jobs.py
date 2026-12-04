"""Read-only persistent-work lower bound for the worker-daemon metrics contract.

A process in a slot scope (including descendants), a same-user workspace process,
a detached process, and even a lone SSH ControlMaster all remain occupied. We do
not infer idle from an empty process registry, an empty argv, or zero CPU usage.
Resident same-user infrastructure is deliberately included rather than trusting
an argv allowlist. Counts are processes, not cards, and must not size admission.

A positive count is a lower bound, not a complete termination proof. The Aurora
cutover removed the legacy drain fence and results gate: until a supported gate
is restored, an empty scan is UNKNOWN, never an advertised zero. No file is
created, no activation is inferred, and no process or service is signalled.
"""
from __future__ import annotations

from collections import Counter
from dataclasses import dataclass
import os
from pathlib import Path
import re
import sys
import time

FIELDS = ('persistent_jobs', 'persistent_jobs_at_ms')
MAX_AGE_MS = 2000
MAX_COUNT = 100000
_SLOT = re.compile(r'/(?:hermes-slot-[^/]+\.scope|hermes-kanban-[^/]+\.slice)(?:/|$)')


@dataclass(frozen=True)
class Census:
    """Bounded diagnostics; errors prohibit a zero, but cannot erase observed work."""

    count: int
    complete: bool
    classes: tuple[tuple[str, int], ...]
    errors: tuple[str, ...]


def _under(path: str, root: Path) -> bool:
    # /proc paths may carry this suffix after workspace removal; that is still work.
    return Path(path.removesuffix(' (deleted)')).is_relative_to(root)


def _process(base: Path) -> tuple[int, str, int, int]:
    """Kernel identity and flags, not process-name/empty-command guesses."""
    raw = (base / 'stat').read_text(encoding='utf-8-sig')
    pid, _, rest = raw.partition(' (')
    _, sep, fields = rest.rpartition(') ')
    parts = fields.split()
    if not sep or len(parts) < 20 or not pid.isdigit():
        raise ValueError('malformed process stat')
    # Fields 9 and 22, relative to state (field 3).
    return int(pid), parts[0], int(parts[6]), int(parts[19])


def _cgroup(base: Path) -> str:
    lines = (base / 'cgroup').read_text(encoding='utf-8-sig').splitlines()
    paths = [line[3:] for line in lines if line.startswith('0::/')]
    if len(paths) != 1:
        raise ValueError('unified cgroup unavailable')
    return paths[0]


def _classify(base: Path, cgroup: str, workspace: Path) -> str:
    """Classification never grants an exemption, including ControlMaster-only scopes."""
    if _SLOT.search(cgroup):
        return 'slot_scope'
    cwd = os.readlink(base / 'cwd')
    if _under(cwd, workspace):
        return 'workspace'
    argv = (base / 'cmdline').read_bytes().split(b'\0')
    if argv and Path(os.fsdecode(argv[0])).name == 'ssh' and (
        b'-M' in argv or b'-N' in argv or any(a.startswith(b'ControlMaster=') or
                                             a.startswith(b'-oControlMaster=') for a in argv)
    ):
        return 'ssh_control_master'
    return 'unscoped'


def census(proc_root: Path = Path('/proc'), *, uid: int | None = None,
           # no-tmp: ok — read-only worker-daemon workspace inventory, not temporary output
           workspace: Path = Path('/tmp/hermes-work'), observer_pid: int | None = None) -> Census:
    """Inspect every PID; all same-uid user processes and all slot-scope UIDs count.

    An unreadable or malformed entry is UNKNOWN, including disappearance of a
    metadata file while the PID directory still exists. A vanished directory is
    an ordinary exit. Scan diagnostics are bounded without truncating the count.
    """
    if not sys.platform.startswith('linux'):
        return Census(0, False, (), ('Linux proc census unavailable',))
    uid = os.getuid() if uid is None else uid  # windows-footgun: ok -- Linux proc census only
    observer_pid = os.getpid() if observer_pid is None else observer_pid
    classes: Counter[str] = Counter()
    errors: list[str] = []
    try:
        entries = list(proc_root.iterdir())
    except OSError as exc:
        return Census(0, False, (), (type(exc).__name__,))
    pids = [p for p in entries if p.name.isdigit()]
    if not pids:
        return Census(0, False, (), ('empty proc inventory',))
    for base in pids:
        if base.name == str(observer_pid):
            continue
        try:
            owner = base.stat().st_uid
            group = _cgroup(base)
            if owner != uid and not _SLOT.search(group):
                continue
            identity = _process(base)
            if identity[0] != int(base.name):
                raise ValueError('process identity changed')
            if identity[2] & 0x00200000:  # PF_KTHREAD; empty argv alone is NOT a kernel thread
                continue
            try:
                kind = 'zombie' if identity[1] == 'Z' else _classify(base, group, workspace)
            except (OSError, ValueError, UnicodeError) as exc:
                kind = 'unclassified'
                if len(errors) < 16:
                    errors.append(f'{base.name}: classification {type(exc).__name__}')
            after = _process(base)
            if (after[0], after[3]) != (identity[0], identity[3]):
                raise ValueError('process identity changed')
            classes[kind] += 1
        except (FileNotFoundError, ProcessLookupError):
            # exists() would suppress some I/O errors. stat() distinguishes exit from unknown.
            try:
                base.stat()
            except (FileNotFoundError, ProcessLookupError):
                continue
            except OSError:
                pass
            if len(errors) < 16:
                errors.append(f'{base.name}: incomplete proc entry')
        except (OSError, ValueError, UnicodeError) as exc:
            if len(errors) < 16:
                errors.append(f'{base.name}: {type(exc).__name__}')
    return Census(sum(classes.values()), not errors, tuple(sorted(classes.items())), tuple(errors))


def collect() -> dict:
    """Worker-daemon API: a fresh positive lower bound, otherwise UNKNOWN.

    Timestamp before scanning, so a slow read cannot rejuvenate its evidence.
    Deliberately no legacy-zero fallback: the cutover removed the enforcement
    hooks, and an activation file by itself cannot establish their existence.
    """
    at_ms = int(time.time() * 1000)
    result = census()
    if not result.count:
        return {}
    return fresh({'persistent_jobs': result.count, 'persistent_jobs_at_ms': at_ms})


def fresh(sample: dict) -> dict:
    """Validate a positive lower bound without restamping or mutation.

    A fresh bare zero is not proof of complete custody or all-ingress fencing.
    No zero protocol exists in this collector; refuse older/injected zero pairs.
    """
    count, stamp = (sample.get(key) for key in FIELDS)
    if (type(count) is int and 0 < count <= MAX_COUNT and type(stamp) is int and stamp > 0
            and 0 <= time.time() * 1000 - stamp <= MAX_AGE_MS):
        return dict(sample)
    return {key: value for key, value in sample.items() if key not in FIELDS}
