"""Frozen session configuration in the existing content-addressed state API."""
from __future__ import annotations

from collections import OrderedDict
from copy import deepcopy
from decimal import Decimal
import hashlib
import json
import math
from threading import Lock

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


# A policy string field above this many UTF-8 bytes is stored out of band; a blob is capped by the CP at 64 KiB
# (worst case 6 escaped bytes per character, so a part is at most 8192 characters).
INLINE_LIMIT = 8192
PART_CHARS = 8192

# Short-lived adapters share immutable, owner-scoped GET hits. Never retain a
# transport (and its credentials), nor expose the cached mutable JSON to callers.
_GET_CACHE_LIMIT = 2048
_GET_CACHE = OrderedDict()
_GET_CACHE_LOCK = Lock()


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
        cache_key = (self.owner, key)
        with _GET_CACHE_LOCK:
            cached = _GET_CACHE.get(cache_key)
            if cached is not None:
                _GET_CACHE.move_to_end(cache_key)
        if cached is not None:
            return deepcopy(cached)

        # Do not hold the cache lock over HTTP; misses/errors must remain retryable.
        response = self.transport.request('GET', '/v1/state/session-configs/' + quote(key), query=self.owner.wire())
        config = self._verify(key, response)
        with _GET_CACHE_LOCK:
            _GET_CACHE[cache_key] = deepcopy(config)
            _GET_CACHE.move_to_end(cache_key)
            if len(_GET_CACHE) > _GET_CACHE_LIMIT:
                _GET_CACHE.popitem(last=False)
        return config

    def encode_receipt(self, raw):
        """Move the policy's large string fields out of the receipt, which the CP caps at 64 KiB.

        ``config_json`` is always stored by reference; any other string field over ``INLINE_LIMIT``
        (``request_json``, ``client_env_json``, ``skills_prompt`` ... which can carry a whole worker
        prompt) is too, split across several blobs when one blob would exceed the CP's 64 KiB cap.
        """
        try:
            receipt = json.loads(raw)
        except (TypeError, ValueError):
            return raw
        if not isinstance(receipt, dict) or not isinstance(receipt.get('policy'), dict):
            return raw
        policy, moved = receipt['policy'], False
        for name, value in sorted(policy.items()):
            if not isinstance(value, str) or not (
                    name == 'config_json' or len(value.encode('utf-8')) > INLINE_LIMIT):
                continue
            # Wrapping the string preserves the caller's exact frozen JSON bytes.
            parts = [value[i:i + PART_CHARS] for i in range(0, len(value), PART_CHARS)] or ['']
            if len(canonical({name: value}).encode('utf-8')) <= 65536:
                parts = [value]
            keys = [self.put({name: part}) for part in parts]
            policy[name] = {'v': 2, 'config_hash': keys[0], **({'parts': keys} if len(keys) > 1 else {})}
            moved = True
        if not moved:
            return raw
        return json.dumps(receipt, ensure_ascii=False, sort_keys=True, separators=(',', ':'))

    def decode_receipt(self, raw):
        try:
            receipt = json.loads(raw)
        except (TypeError, ValueError):
            return raw
        if not isinstance(receipt, dict) or not isinstance(receipt.get('policy'), dict):
            return raw
        policy, moved = receipt['policy'], False
        for name, ref in list(policy.items()):
            if not isinstance(ref, dict) or ref.get('v') != 2:
                continue
            keys = ref.get('parts', [ref.get('config_hash')])
            if (not isinstance(keys, list) or not keys or keys[0] != ref.get('config_hash')
                    or any(not isinstance(key, str) for key in keys)):
                raise StoreUnavailable('Invalid frozen configuration reference')
            parts = [self.get(key).get(name) for key in keys]
            if any(not isinstance(part, str) for part in parts):
                raise StoreUnavailable('Invalid frozen configuration reference')
            policy[name] = ''.join(parts)
            moved = True
        if not moved:
            return raw
        return json.dumps(receipt, ensure_ascii=False, sort_keys=True, separators=(',', ':'))
