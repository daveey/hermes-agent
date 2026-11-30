"""Root-published derived attestation data. No execution, pickle or reader writes.

The publisher is a privileged post-deploy step, not part of CLI startup. Cache
entries certify compiler/parser output, never source ownership or audit coverage.
Run this file with a trusted interpreter and reviewed bytes; see the deployment
recipe in docs/attestation-cache.md.
"""
import base64
import csv
import hashlib
import json
import marshal
import os
from pathlib import Path
import stat
import sys

from types import CodeType

CACHE_ROOT = Path('/var/cache/hermes-attestation/v1')
MAX_ENTRY = 64 * 1024 * 1024
VERSION = 1


def codes(code):
    yield code
    for value in code.co_consts:
        if isinstance(value, CodeType):
            yield from codes(value)


def same(actual, expected):
    # CodeType equality omits filename; require it recursively as well.
    return (actual == expected and
            tuple(c.co_filename for c in codes(actual)) ==
            tuple(c.co_filename for c in codes(expected)))


_PRIMITIVES = frozenset((str, bytes, int, float, complex, bool, type(None), type(Ellipsis)))


def _normalize(value, memo):
    """Tag constants before native serialization; never execute the copied code.

    Marshal v2 encodes every CodeType field without references or intern flags,
    but cannot encode slices and accepts mutable buffers as bytes. Normalize
    only the finite compiler constant types, tagging ALL literal tuples so none
    can impersonate a slice or frozenset. Keep identity owners alive only for
    this traversal; no value or verdict survives the top-level digest call.
    """
    kind = type(value)
    if kind in _PRIMITIVES:
        return value
    identity = id(value)
    cached = memo.get(identity)
    if cached is not None:
        return cached[1]
    if kind is CodeType:
        result = value.replace(co_consts=tuple(_normalize(v, memo) for v in value.co_consts))
    elif kind is tuple:
        result = ('tuple', tuple(_normalize(v, memo) for v in value))
    elif kind is slice:
        result = ('slice', _normalize(value.start, memo), _normalize(value.stop, memo),
                  _normalize(value.step, memo))
    elif kind is frozenset:
        # Sort only encoded bytes, never incomparable elements; retain equal-key
        # NaNs as separate elements rather than collapsing them through a dict.
        items = (_normalize(v, memo) for v in value)
        result = ('frozenset', tuple(sorted(items, key=lambda item: marshal.dumps(item, 2))))
    else:
        raise ValueError('uncacheable constant')
    memo[identity] = (value, result)
    return result


def _digest(value):
    # Version 2 retains floating-point bits but has no reference/intern table.
    # This is encoding only: no marshal.loads or execution of normalized code.
    return hashlib.sha256(b'code-normalized-marshal-v2:' + marshal.dumps(_normalize(value, {}), 2)).digest()


def code_digest(code):
    return _digest(code).hex()


def compiler_key(source, filename, optimize=None):
    blob = hashlib.sha1(b'blob ' + str(len(source)).encode() + b'\0' + source).hexdigest()
    return ['code', VERSION, blob, hashlib.sha256(source).hexdigest(), filename,
            sys.flags.optimize if optimize is None else optimize, sys.version,
            sys.implementation.name, sys.implementation.cache_tag, 'exec:flags=0:dont_inherit:digest-v3:marshal-v2']


def _name(key):
    return hashlib.sha256(json.dumps(key, ensure_ascii=True, separators=(',', ':')).encode()).hexdigest() + '.json'


def _trusted(st, directory=False):
    return (st.st_uid == 0 and not st.st_mode & 0o022
            and (stat.S_ISDIR(st.st_mode) if directory else stat.S_ISREG(st.st_mode)))


def read(key):
    """Open from / using no-follow directory fds. Untrusted/missing => miss.

    Checking the opened descriptors (including every ancestor) prevents rename,
    symlink and user-owned-parent substitution. Unsupported platforms just miss.
    """
    if os.name != 'posix' or not hasattr(os, 'O_NOFOLLOW'):
        return None
    fd = None
    try:
        fd = os.open('/', os.O_RDONLY | os.O_DIRECTORY)
        if not _trusted(os.fstat(fd), True):
            return None
        for part in CACHE_ROOT.parts[1:]:
            child = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
            os.close(fd)
            fd = child
            if not _trusted(os.fstat(fd), True):
                return None
        child = os.open(_name(key), os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=fd)
        os.close(fd)
        fd = child
        before = os.fstat(fd)
        if not _trusted(before) or before.st_nlink != 1 or before.st_size > MAX_ENTRY:
            return None
        with os.fdopen(fd, 'rb') as stream:
            fd = None
            data = stream.read(MAX_ENTRY + 1)
            after = os.fstat(stream.fileno())
        if len(data) > MAX_ENTRY or (before.st_size, before.st_mtime_ns, before.st_ctime_ns) != (
                after.st_size, after.st_mtime_ns, after.st_ctime_ns):
            return None
        entry = json.loads(data)
        return entry['value'] if entry['key'] == key else None
    except (OSError, ValueError, KeyError, TypeError):
        return None
    finally:
        if fd is not None:
            os.close(fd)


def expected_digests(source, filename):
    value = read(compiler_key(source, filename))
    if not isinstance(value, list) or not value or not all(
            isinstance(v, str) and len(v) == 64 and all(c in '0123456789abcdef' for c in v) for v in value):
        return None
    return value


def matches(source, code, *, nested=False):
    value = expected_digests(source, code.co_filename)
    if value is None:
        return None
    digest = code_digest(code)
    return digest in value if nested else digest == value[0]


def parse_record(record):
    """Lossless accepted-row sequence: duplicate owners remain ambiguous."""
    rows = []
    for row in csv.reader(record.decode('utf-8', 'replace').splitlines()):
        if len(row) < 3 or not row[1].startswith('sha256='):
            continue
        relative = Path(row[0])
        if relative.is_absolute() or '..' in relative.parts:
            continue
        try:
            digest = base64.urlsafe_b64decode(row[1][7:] + '=' * (-len(row[1][7:]) % 4)).hex()
            size = int(row[2])
        except ValueError:
            continue
        rows.append([str(relative), digest, size])
    return rows


def record_rows(record):
    key = ['record', VERSION, hashlib.sha256(record).hexdigest()]
    cached = read(key)
    # Root-published JSON is data only; malformed values fall back to the parser.
    if isinstance(cached, list) and all(
            isinstance(r, list) and len(r) == 3 and isinstance(r[0], str)
            and not os.path.isabs(r[0]) and '..' not in r[0].replace('\\', '/').split('/')
            and isinstance(r[1], str) and type(r[2]) is int for r in cached):
        return cached
    return parse_record(record)


def publish(key, value):
    import tempfile

    if getattr(os, 'geteuid', lambda: -1)() != 0:
        raise PermissionError('only root may publish attestation cache entries')
    CACHE_ROOT.parent.mkdir(parents=True, exist_ok=True, mode=0o755)
    CACHE_ROOT.mkdir(exist_ok=True, mode=0o755)
    # Reuse the reader's ancestry policy before opening a writable temp file.
    for parent in (CACHE_ROOT, *CACHE_ROOT.parents):
        if parent.is_symlink() or not _trusted(parent.stat(), True):
            raise PermissionError('untrusted cache directory: ' + str(parent))
    payload = json.dumps({'key': key, 'value': value}, separators=(',', ':')).encode()
    if len(payload) > MAX_ENTRY:
        raise ValueError('cache entry limit')
    fd, temp = tempfile.mkstemp(prefix='.publish-', dir=CACHE_ROOT)
    try:
        with os.fdopen(fd, 'wb') as stream:
            stream.write(payload)
            stream.flush()
            os.fsync(stream.fileno())
            os.fchmod(stream.fileno(), 0o644)
        os.replace(temp, CACHE_ROOT / _name(key))
    finally:
        Path(temp).unlink(missing_ok=True)


def prewarm(root, sites=()):
    """Compile (never import/execute) deployed source, all optimization levels.

    Keys include both fresh source hashes, the exact filename and interpreter
    version. The runtime still checks the pinned Git blob before consulting us.
    """
    count = 0
    def sources(directory):
        for base, dirs, files in os.walk(Path(directory).resolve(), followlinks=False):
            dirs[:] = [d for d in dirs if not d.startswith('.') and d not in
                       ('venv', 'node_modules', '__pycache__')]
            for name in files:
                if name.endswith('.py'):
                    yield Path(base) / name
    paths = list(sources(root))
    # Include actual import locations: dependencies and stdlib, excluding pycache.
    for site in sites:
        paths.extend(sources(site))
    for path in sorted(set(paths)):
        if path.is_symlink() or path.stat().st_size > 2 * 1024 * 1024:
            continue
        with path.open('rb') as stream:
            source = stream.read(2 * 1024 * 1024 + 1)
        if len(source) > 2 * 1024 * 1024:
            continue
        for optimize in (0, 1, 2):
            try:
                code = compile(source, str(path), 'exec', flags=0, dont_inherit=True, optimize=optimize)
            except (SyntaxError, ValueError):
                continue
            publish(compiler_key(source, str(path), optimize), [code_digest(item) for item in codes(code)])
            count += 1
    for site in sites:
        for record in Path(site).glob('*.dist-info/RECORD'):
            if record.stat().st_size <= MAX_ENTRY:
                with record.open('rb') as stream:
                    data = stream.read(MAX_ENTRY + 1)
                if len(data) <= MAX_ENTRY:
                    publish(['record', VERSION, hashlib.sha256(data).hexdigest()], parse_record(data))
    return count


if __name__ == '__main__':
    import argparse
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('root')
    parser.add_argument('--site', action='append', default=[])
    args = parser.parse_args()
    if getattr(os, 'geteuid', lambda: -1)() != 0:
        parser.error('privileged post-deploy publisher required')
    print(json.dumps({'compiled_entries': prewarm(args.root, args.site)}))
