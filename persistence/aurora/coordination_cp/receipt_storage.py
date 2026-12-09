"""Lossless storage references at the CP wire boundary, not in pure reducers.

Only versioned storage envelopes are expanded. Inline historical receipts stay
literal. Metadata, routing, identities and cut/revision tokens are not rewritten.
"""
from __future__ import annotations

import hashlib
import json

from ...core.errors import StoreUnavailable
from ...sqlite.conversation._store.local import POLICY_PREFIX
from ...sqlite.conversation._store.terminal import RESULT_PREFIX
from .snapshots import Snapshots, canonical
from .receipt_retirement import AUDIT_PREFIX

INLINE_RESULT_BYTES = 128 * 1024
MAX_RESULT_BYTES = 64 * 1024 * 1024
CHUNK_CHARS = 256 * 1024
RESULT_TAG = '_aurora_result_snapshot_v1'


class ResultStorage:
    def __init__(self, snapshots: Snapshots) -> None:
        self.snapshots = snapshots

    def store(self, text):
        if text is None:
            return None
        encoded = text.encode('utf-8')
        if len(encoded) > MAX_RESULT_BYTES:
            raise StoreUnavailable('Aurora admission result exceeds 64 MiB storage budget')
        # Escape a caller's envelope-looking object by snapshotting it too.
        try:
            value = json.loads(text)
        except (TypeError, ValueError):
            value = None
        if len(encoded) <= INLINE_RESULT_BYTES and not (isinstance(value, dict) and RESULT_TAG in value):
            return text
        chunks = [self.snapshots.put(text[i:i + CHUNK_CHARS]) for i in range(0, len(text), CHUNK_CHARS)]
        return canonical({RESULT_TAG: {'chunks': chunks, 'byte_size': len(encoded),
            'sha256': hashlib.sha256(encoded).hexdigest()}}).decode('utf-8')

    def load(self, text):
        if text is None:
            return None
        try:
            value = json.loads(text)
        except (TypeError, ValueError):
            return text
        try:
            if not isinstance(value, dict) or value.keys() != {RESULT_TAG}:
                return text
            ref = value[RESULT_TAG]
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
            # Decode exactly once: a caller's envelope-like result is literal.
            return restored
        except (TypeError, ValueError, UnicodeError, OverflowError, RecursionError) as exc:
            raise StoreUnavailable('Invalid Aurora admission result snapshot') from exc


class ReceiptStorage:
    def __init__(self, snapshots: Snapshots) -> None:
        self.snapshots = snapshots
        self.results = ResultStorage(snapshots)

    def policy(self, text, *, write):
        try:
            value = json.loads(text)
        except (TypeError, ValueError):
            return text  # unrelated malformed historical cells remain opaque
        if not isinstance(value, dict) or not isinstance(value.get('policy'), dict):
            return text
        config = value['policy'].get('config_json')
        if write:
            if not isinstance(config, str):
                return text
            # Imported opaque/noncanonical cells are not migration candidates.
            # In particular, never collapse duplicate labels in a full graph write.
            if canonical(value).decode('utf-8') != text:
                return text
            value['policy']['config_json'] = {'v': 1, 'config_hash': self.snapshots.put(config)}
        else:
            if not (isinstance(config, dict) and config.keys() == {'v', 'config_hash'}
                    and type(config['v']) is int and config['v'] == 1):
                return text
            restored = self.snapshots.get(config['config_hash'])
            if not isinstance(restored, str):
                raise StoreUnavailable('Aurora frozen config snapshot is not a string')
            value['policy']['config_json'] = restored
        return canonical(value).decode('utf-8')

    def rows(self, value, *, write):
        """Visit row envelopes only; never parse arbitrary application strings."""
        if isinstance(value, list):
            return [self.rows(item, write=write) for item in value]
        if not isinstance(value, dict):
            return value
        if value.get('table') == 'metadata.entries':
            return value
        if value.keys() == {'key', 'value'} and isinstance(value['key'], str) and isinstance(value['value'], str):
            key, text = value['key'], value['value']
            if key.startswith((POLICY_PREFIX, AUDIT_PREFIX)):
                return dict(value, value=self.policy(text, write=write))
            if key.startswith(RESULT_PREFIX):
                return dict(value, value=self.results.store(text) if write else self.results.load(text))
            return value
        return {key: item if key == 'metadata' else self.rows(item, write=write) for key, item in value.items()}

    def request(self, path, body):
        value = self.rows(body, write=True)
        if isinstance(value, dict) and path.endswith('/adoption/transition/replace') and isinstance(value.get('receipt_json'), str):
            value['receipt_json'] = self.policy(value['receipt_json'], write=True)
        return value

    def response(self, path, value):
        if path == 'runtime/bindings/receipt/read' and isinstance(value.get('value'), str):
            return dict(value, value=self.policy(value['value'], write=False))
        return self.rows(value, write=False)
