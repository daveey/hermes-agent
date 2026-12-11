"""Frozen session configuration in the existing content-addressed state API."""
from __future__ import annotations

from decimal import Decimal
import hashlib
import json
import math

from ..core.errors import StoreUnavailable
from ._transport import quote


def canonical(value):
    # Match PostgreSQL JSONB's numeric representation used by the CP hash.
    if isinstance(value, dict):
        return '{' + ','.join(json.dumps(k, ensure_ascii=False) + ':' + canonical(v) for k, v in sorted(value.items())) + '}'
    if isinstance(value, list):
        return '[' + ','.join(canonical(v) for v in value) + ']'
    if isinstance(value, float):
        if not math.isfinite(value):
            raise ValueError('Configuration numbers must be finite')
        return format(Decimal(str(value)).normalize(), 'f') if value else '0'
    return json.dumps(value, ensure_ascii=False, allow_nan=False)


class SessionConfigs:
    def __init__(self, transport, owner):
        self.transport, self.owner = transport, owner

    def put(self, config):
        encoded = canonical(config).encode('utf-8')
        if len(encoded) > 65536:
            raise StoreUnavailable('Frozen session configuration exceeds 64 KiB')
        key = hashlib.sha256(encoded).hexdigest()
        response = self.transport.request('PUT', '/v1/state/session-configs/' + key,
            body={**self.owner.wire(), 'config': config, 'ttl_seconds': 2592000})
        self._verify(key, response)
        return key

    def _verify(self, key, response):
        if (not isinstance(response, dict) or response.get('config_hash') != key or not isinstance(response.get('config'), dict)
                or hashlib.sha256(canonical(response['config']).encode('utf-8')).hexdigest() != key):
            raise StoreUnavailable('Invalid frozen session configuration')
        return response['config']

    def get(self, key):
        response = self.transport.request('GET', '/v1/state/session-configs/' + quote(key), query=self.owner.wire())
        return self._verify(key, response)

    def encode_receipt(self, raw):
        try:
            receipt = json.loads(raw)
        except (TypeError, ValueError):
            return raw
        if not isinstance(receipt, dict) or not isinstance(receipt.get('policy'), dict):
            return raw
        config = receipt['policy'].get('config_json')
        if not isinstance(config, str):
            return raw
        # Wrapping the string preserves the caller's exact frozen JSON bytes.
        key = self.put({'config_json': config})
        receipt['policy']['config_json'] = {'v': 2, 'config_hash': key}
        return json.dumps(receipt, ensure_ascii=False, sort_keys=True, separators=(',', ':'))

    def decode_receipt(self, raw):
        try:
            receipt = json.loads(raw)
        except (TypeError, ValueError):
            return raw
        if not isinstance(receipt, dict) or not isinstance(receipt.get('policy'), dict):
            return raw
        ref = receipt['policy'].get('config_json')
        if not isinstance(ref, dict) or ref.get('v') != 2:
            return raw
        config = self.get(ref['config_hash'])
        if not isinstance(config.get('config_json'), str):
            raise StoreUnavailable('Invalid frozen configuration reference')
        receipt['policy']['config_json'] = config['config_json']
        return json.dumps(receipt, ensure_ascii=False, sort_keys=True, separators=(',', ':'))
