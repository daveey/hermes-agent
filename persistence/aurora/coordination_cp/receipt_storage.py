"""Lossless storage references at the CP wire boundary, not in pure reducers.

Only versioned storage envelopes are expanded. Inline historical receipts stay
literal. Metadata, routing, identities and cut/revision tokens are not rewritten.
"""
from __future__ import annotations

import hashlib
import json

from ...core.errors import StoreUnavailable
from ...authority.metadata_keys import POLICY_PREFIX
from ...authority.terminal import RESULT_PREFIX
from .snapshots import Snapshots, canonical
from .receipt_retirement import AUDIT_PREFIX

INLINE_RESULT_BYTES = 128 * 1024
MAX_RESULT_BYTES = 64 * 1024 * 1024
CHUNK_CHARS = 256 * 1024
RESULT_TAG = 'aurora-result-snapshot-v1:'


class ResultStorage:
    def __init__(self, snapshots: Snapshots) -> None:
        self.snapshots = snapshots

    def store(self, text):
        if text is None:
            return None
        encoded = text.encode('utf-8')
        if len(encoded) > MAX_RESULT_BYTES:
            raise StoreUnavailable('Aurora admission result exceeds 64 MiB storage budget')
        # Every valid legacy result is JSON. This non-JSON wire prefix cannot
        # collide with a caller's arbitrary JSON keys, unlike an object marker.
        if len(encoded) <= INLINE_RESULT_BYTES:
            return text
        chunks = [self.snapshots.put(text[i:i + CHUNK_CHARS]) for i in range(0, len(text), CHUNK_CHARS)]
        return RESULT_TAG + canonical({'chunks': chunks, 'byte_size': len(encoded),
            'sha256': hashlib.sha256(encoded).hexdigest()}).decode('utf-8')

    def load(self, text):
        if text is None or not text.startswith(RESULT_TAG):
            return text
        try:
            ref = json.loads(text[len(RESULT_TAG):])
            if (not isinstance(ref, dict) or ref.keys() != {'chunks', 'byte_size', 'sha256'}
                    or type(ref['byte_size']) is not int or not 0 < ref['byte_size'] <= MAX_RESULT_BYTES
                    or not isinstance(ref['chunks'], list) or not 1 <= len(ref['chunks']) <= 256):
                raise ValueError('result reference')
            parts, size = [], 0
            for key in ref['chunks']:
                part = self.snapshots.get(key)
                if not isinstance(part, str) or len(part) > CHUNK_CHARS:
                    raise ValueError('result chunk')
                size += len(part.encode('utf-8'))
                if size > ref['byte_size']:
                    raise ValueError('result size')
                parts.append(part)
            restored = ''.join(parts)
            if (size != ref['byte_size']
                    or hashlib.sha256(restored.encode('utf-8')).hexdigest() != ref['sha256']):
                raise ValueError('result integrity')
            return restored
        except (TypeError, ValueError, UnicodeError, OverflowError, RecursionError) as exc:
            raise StoreUnavailable('Invalid Aurora admission result snapshot') from exc


class ReceiptStorage:
    def __init__(self, snapshots: Snapshots) -> None:
        self.snapshots = snapshots
        self.results = ResultStorage(snapshots)

    def policy(self, text, *, write, absent=None):
        try:
            value = json.loads(text)
        except (TypeError, ValueError, RecursionError):
            return text  # unrelated malformed historical cells remain opaque
        if not isinstance(value, dict) or not isinstance(value.get('policy'), dict):
            return text
        config = value['policy'].get('config_json')
        if write:
            if not isinstance(config, str):
                return text
            # Imported opaque/noncanonical cells are not migration candidates.
            # In particular, never collapse duplicate labels in a full graph write.
            try:
                eligible = canonical(value).decode('utf-8') == text
            except (TypeError, ValueError, UnicodeError, OverflowError, RecursionError):
                eligible = False
            if not eligible:
                return text
            value['policy']['config_json'] = {'v': 1, 'config_hash': self.snapshots.put(config)}
        else:
            if not (isinstance(config, dict) and config.keys() == {'v', 'config_hash'}
                    and type(config['v']) is int and config['v'] == 1):
                return text
            h = config['config_hash']
            if absent is not None and h in absent:
                return text
            restored = self.snapshots.get_if_present(h)
            if restored is None:
                # An already-pruned historical v1 snapshot (HTTP 404) stays an
                # opaque reference on the graph wire so unrelated coordination
                # reads/writes do not brick the gateway; per-session recovery
                # refuses and quarantines the unresolvable receipt individually.
                if absent is not None:
                    absent.add(h)
                return text
            if not isinstance(restored, str):
                raise StoreUnavailable('Aurora frozen config snapshot is not a string')
            value['policy']['config_json'] = restored
        return canonical(value).decode('utf-8')

    def rows(self, value, *, write, _absent=None):
        """Visit row envelopes only; never parse arbitrary application strings."""
        absent = set() if (not write and _absent is None) else _absent
        if isinstance(value, list):
            return [self.rows(item, write=write, _absent=absent) for item in value]
        if not isinstance(value, dict):
            return value
        if value.get('table') == 'metadata.entries':
            return value
        if value.keys() == {'key', 'value'} and isinstance(value['key'], str) and isinstance(value['value'], str):
            key, text = value['key'], value['value']
            if key.startswith((POLICY_PREFIX, AUDIT_PREFIX)):
                return dict(value, value=self.policy(text, write=write, absent=absent))
            if key.startswith(RESULT_PREFIX):
                return dict(value, value=self.results.store(text) if write else self.results.load(text))
            return value
        return {key: item if key == 'metadata' or write and key == 'original'
                else self.rows(item, write=write, _absent=absent) for key, item in value.items()}

    def request(self, path, body):
        return self.rows(body, write=True)

    def response(self, path, value):
        # Adoption's server comparison permits ONLY lineage/target changes. Its
        # raw original and replacement retain the same inline-or-hash policy.
        if path.endswith('/adoption/transition/read'):
            return value
        if path == 'runtime/bindings/receipt/read' and isinstance(value.get('value'), str):
            return dict(value, value=self.policy(value['value'], write=False))
        return self.rows(value, write=False)
