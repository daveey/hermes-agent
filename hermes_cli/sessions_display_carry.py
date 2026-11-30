"""Successor boot carry of the sessions display boot views. [daveey]

Why: a natural backend roll starts the successor while its predecessor still serves. The successor's
first canonical capture (a fresh child reading every profile DB and all annotation families) lands
3-4 s after its listener, so /api/profiles/sessions and the sidebar answered 503 for the first
~6 s of every successor (t_01a212b89c795145 natural-144: 6.3 s direct, 7.2 s proxy).

What: the serving owner keeps the last committed body of its boot views (the selectors
``SessionsRuntime.start`` demands) in one owner-private file under the display home's ``state/``.
A successor of the SAME checkout generation and the same scope seeds its store with each body while
that body is still inside the validity window the capture itself declared (``valid_until``, i.e.
the same freshness contract steady-state facts carry). The seeded fact keeps its original
``observed_at``/``valid_until``, so the store's expiry marks it unavailable exactly when a fact of
the predecessor would have expired; the successor's first live capture replaces it.

Not carried: a body from another checkout generation (its JSON shape may differ), another scope,
an expired or malformed body, a selector outside the boot views. Any doubt = no carry (the
ordinary honest 503 until the first capture). Rollback: HERMES_SESSIONS_DISPLAY_CARRY=0 disables
both reading and writing.
"""
from __future__ import annotations

import json
import logging
import os
from pathlib import Path
import tempfile
import threading
import time

logger = logging.getLogger(__name__)

VERSION = 1
FILENAME = 'sessions-display-carry-v1.json'
# A write per committed change would rewrite ~2.6 MB every capture batch (~5 s). One write per
# interval bounds the I/O; the successor's validity check bounds what an older write can serve.
MIN_WRITE_INTERVAL_S = 10.0
MAX_FILE_BYTES = 16 * 1024 * 1024
# A legacy body's validity: the native source's own (``valid_until = observed + 2 * refresh_seconds``).
VALIDITY_S = 60.0


def enabled(environ=None) -> bool:
    """Rollback: HERMES_SESSIONS_DISPLAY_CARRY=0 restores no carry at all."""
    # health: allow HX002 -- creator-defined rollback switch, never a credential
    return (os.environ if environ is None else environ).get('HERMES_SESSIONS_DISPLAY_CARRY', '1').strip() != '0'


def carry_path(display_home) -> Path:
    return Path(display_home) / 'state' / FILENAME


def _checkout_root() -> str:
    from hermes_cli._startup_fast import project_root_str
    return project_root_str()


def _generation():
    """The checkout revision this process BOOTED on (``hermes_bootstrap`` records it before the tree
    imports), and only while the checkout on disk still is that revision.

    Never the disk revision alone: a process booted on A whose checkout is pulled to B before its
    first write would label A-shaped bodies as B, and a B successor would seed them. No boot record,
    an unresolved ref, or a checkout that moved since boot = None = no carry (read or write)."""
    from hermes_cli.git_fingerprint import process_boot_fingerprint, read_git_revision_fingerprint
    root = _checkout_root()
    boot = process_boot_fingerprint(root)
    if not boot or boot.endswith(':unresolved'):
        return None
    return boot if read_git_revision_fingerprint(Path(root)) == boot else None


def _scope_token(scope) -> list:
    return [scope.install_id, scope.profile_id, scope.board_id]


class DisplayCarry:
    """One owner's carry file: ``seed`` once at start, ``save`` after commits (feed thread)."""

    def __init__(self, display_home, scope, views, *, generation=None, clock=None,
                 min_interval=MIN_WRITE_INTERVAL_S):
        self.path = carry_path(display_home)
        self.scope = scope
        # [(name, selector)] in demand order; only these are ever written or seeded.
        self.views = [(name, dict(selector)) for name, selector in views]
        self._generation = generation
        self._clock = clock or (lambda: time.time())
        self._min_interval = min_interval
        self._last_write = None
        self._last_written = None
        self._offered = {}  # view key -> newest legacy entry
        self._lock = threading.Lock()

    def generation(self):
        # Re-evaluated on every load/write (two small .git reads, at most once per interval): a
        # checkout that moves after boot stops this owner's writes from then on.
        return self._generation if self._generation is not None else _generation()

    def _keys(self):
        from hermes_cli.fact_store import view_key
        return [(view_key(self.scope, name, selector), name, selector) for name, selector in self.views]

    def seed(self, store) -> int:
        """Publish every carried boot view still inside its validity window; returns how many."""
        facts = self.load()
        if facts:
            store.publish(facts)
        return len(facts)

    def load(self) -> list:
        from hermes_cli.fact_contract import Fact
        try:
            generation = self.generation()
            if generation is None:
                return []
            with open(self.path, 'rb') as handle:
                raw = handle.read(MAX_FILE_BYTES + 1)
            if len(raw) > MAX_FILE_BYTES:
                return []
            doc = json.loads(raw)
            if (not isinstance(doc, dict) or doc.get('version') != VERSION
                    or doc.get('generation') != generation or doc.get('scope') != _scope_token(self.scope)):
                return []
            entries = doc.get('views')
            if not isinstance(entries, list):
                return []
            now = self._clock()
            by_token = {}
            for entry in entries:
                if not isinstance(entry, dict):
                    continue
                token = json.dumps([entry.get('name'), entry.get('selector')], sort_keys=True,
                                   separators=(',', ':'), allow_nan=False)
                by_token[token] = entry
            facts = []
            for key, name, selector in self._keys():
                entry = by_token.get(key.id)
                if entry is None:
                    continue
                observed, valid_until, body = entry.get('observed_at'), entry.get('valid_until'), entry.get('encoded')
                if (type(observed) not in (int, float) or type(valid_until) not in (int, float)
                        or not isinstance(body, str) or not observed <= now < valid_until):
                    continue
                encoded = body.encode('utf-8')
                parsed = json.loads(encoded)
                if not isinstance(parsed, dict):
                    continue
                # Source vector empty: no capture serial of THIS owner produced it.
                facts.append(Fact(key, {'encoded': encoded}, observed_at=float(observed),
                                  valid_until=float(valid_until), health='fresh'))
            return facts
        except FileNotFoundError:
            return []
        except Exception:  # health: allow BLE001 -- any doubt about the carry is no carry (honest 503)
            logger.debug('sessions display carry unreadable; not seeded', exc_info=True)
            return []

    def save(self, store, *, force=False) -> bool:
        """Write the current fresh boot views when changed, at most once per interval. Never raises."""
        try:
            with self._lock:
                if not self._due(force):
                    return False
                snapshot = store.snapshot(self.scope)
                entries = []
                for key, name, selector in self._keys():
                    fact = snapshot.get(key)
                    if (fact is None or fact.health != 'fresh' or fact.error_code is not None
                            or fact.valid_until is None or not fact.source_vector):
                        continue  # only bodies this owner captured itself, never a carried seed
                    encoded = fact.value.get('encoded')
                    if not isinstance(encoded, bytes):
                        continue
                    entries.append((key, name, selector, fact.observed_at, fact.valid_until, encoded))
                return self._write(entries)
        except Exception:  # health: allow BLE001 -- the carry is an optimization; capture must never fail for it
            logger.debug('sessions display carry not written', exc_info=True)
            return False

    def offer(self, name, selector, encoded, observed_at, *, force=False) -> bool:
        """A legacy (non-native) serving owner's freshly computed boot-view body, read at or after
        ``observed_at``. Kept with the newest body of every other boot view; written as ``save``
        is (changed, at most once per interval). Never raises."""
        try:
            from hermes_cli.fact_store import view_key
            key = view_key(self.scope, name, selector)
            with self._lock:
                if not any(key == known for known, _name, _selector in self._keys()):
                    return False
                if not isinstance(encoded, bytes):
                    return False
                held = self._offered.get(key)
                if held is None or held[3] <= observed_at:
                    self._offered[key] = (key, name, dict(selector), float(observed_at),
                                          float(observed_at) + VALIDITY_S, encoded)
                if not self._due(force):
                    return False
                now = self._clock()
                return self._write([entry for entry in self._offered.values() if entry[4] > now])
        except Exception:  # health: allow BLE001 -- the carry is an optimization; a request must never fail for it
            logger.debug('sessions display carry offer not written', exc_info=True)
            return False

    def due(self, force=False):
        """A write would not be throttled now (an unlocked hint; ``_write`` callers re-check)."""
        return self._due(force)

    def _due(self, force):
        return force or self._last_write is None or self._clock() - self._last_write >= self._min_interval

    def _write(self, entries) -> bool:
        """Under ``_lock``: atomically replace the file with ``entries`` unless nothing changed."""
        now = self._clock()
        generation = self.generation()
        if generation is None:
            return False
        identity = [(entry[0], entry[3]) for entry in entries]
        if not entries or identity == self._last_written:
            return False
        doc = json.dumps({'version': VERSION, 'generation': generation, 'scope': _scope_token(self.scope),
                          'written_at': now,
                          'views': [{'name': name, 'selector': selector, 'observed_at': observed,
                                     'valid_until': valid_until, 'encoded': encoded.decode('utf-8')}
                                    for _key, name, selector, observed, valid_until, encoded in entries]},
                         separators=(',', ':'), allow_nan=False).encode('utf-8')
        if len(doc) > MAX_FILE_BYTES:
            return False
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(prefix='.' + FILENAME + '.', dir=self.path.parent)
        try:
            with os.fdopen(fd, 'wb') as handle:  # mkstemp: owner-only 0600
                handle.write(doc)
            os.replace(tmp, self.path)
        except BaseException:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise
        self._last_write, self._last_written = now, identity
        return True


# The legacy serving owner's carry (None everywhere else: capture children, CLI callers, tests that
# never install one). Only the serving backend's sessions lifespan installs it.
_legacy_writer = None


class _DeferredCarry:
    """A legacy writer whose display home is resolved on its first offer (a request worker
    thread), so installing it adds no profile enumeration or other effect to legacy startup."""

    def __init__(self, resolve_home, views):
        self.views = [(name, dict(selector)) for name, selector in views]
        self._resolve_home = resolve_home
        self._carry = None
        self._resolved = False
        self._lock = threading.Lock()

    def carry(self):
        with self._lock:
            if not self._resolved:
                try:
                    home = self._resolve_home()
                    self._carry = DisplayCarry(home, _display_scope(home), self.views)
                except Exception:  # health: allow BLE001 -- unresolvable home = no carry (honest 503)
                    logger.debug('sessions display carry home unresolved', exc_info=True)
                    self._carry = None
                self._resolved = True
            return self._carry

    @property
    def path(self):
        carry = self.carry()
        return None if carry is None else carry.path

    def due(self, force=False):
        carry = self.carry()
        return carry is not None and carry.due(force)

    def offer(self, name, selector, encoded, observed_at, *, force=False):
        carry = self.carry()
        return carry is not None and carry.offer(name, selector, encoded, observed_at, force=force)


def _display_scope(display_home):
    """The scope ``SessionsRuntime`` uses for the same display home."""
    from hermes_cli.fact_contract import Scope
    return Scope(str(display_home), 'sessions-display')


def install_legacy_writer(display_home=None, scope=None, *, resolve_home=None):
    """Legacy (HERMES_FACTS_SESSIONS=0) serving owner: its fresh boot-view bodies feed the carry.
    ``resolve_home`` defers finding the display home to the first offer."""
    global _legacy_writer
    if not enabled():
        return None
    from hermes_cli.sessions_fact_routes import selector_for
    import inspect
    from hermes_cli.web_routers import profiles
    default = selector_for(inspect.signature(profiles.get_profiles_sessions), (), {})
    sidebar = selector_for(inspect.signature(profiles.get_profiles_sessions_sidebar), (), {})
    views = boot_views(default, sidebar)
    if resolve_home is not None:
        _legacy_writer = _DeferredCarry(resolve_home, views)
    else:
        _legacy_writer = DisplayCarry(display_home, scope if scope is not None else _display_scope(display_home), views)
    return _legacy_writer


def uninstall_legacy_writer(writer):
    global _legacy_writer
    if _legacy_writer is writer:
        _legacy_writer = None


def boot_views(default, sidebar=None):
    """The selectors ``SessionsRuntime.start`` demands, in its order (sidebar only with a batch reader)."""
    views = [('sessions', dict(default))]
    if sidebar is not None:
        views.append(('sessions', {**default, 'limit': 50, 'min_messages': 1}))
        views.append(('sessions_sidebar', dict(sidebar)))
    return views


def offers(name):
    """Decorator form of :func:`offering`."""
    return lambda func: offering(name, func)


def offering(name, func):
    """Wrap a legacy HTTP reader: a fresh result for a boot selector is offered to the installed
    legacy writer (computed in the reader's worker thread, never on the loop)."""
    import functools
    import inspect
    signature = inspect.signature(func)

    @functools.wraps(func)
    def wrapped(*args, **kwargs):
        writer = _legacy_writer
        if writer is None:
            return func(*args, **kwargs)
        observed = time.time()
        result = func(*args, **kwargs)
        try:
            # Encode a second time only when a write is due (at most once per interval).
            if isinstance(result, dict) and not result.get('errors') and writer.due():
                from hermes_cli.sessions_fact_routes import selector_for
                selector = selector_for(signature, args, kwargs)
                if any(view == (name, selector) for view in writer.views):
                    from hermes_cli.web_json_response import native_json_response
                    writer.offer(name, selector, native_json_response(result).body, observed)
        except Exception:  # health: allow BLE001 -- the carry must never fail a legacy read
            logger.debug('sessions display carry offer failed', exc_info=True)
        return result

    return wrapped
