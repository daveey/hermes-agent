"""Profile-scoped signed notification producer, without SQLite fallbacks."""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import re
import urllib.parse
from dataclasses import dataclass, field
from typing import Literal

from agent.secret_scope import get_secret_str

_NAME = re.compile(r'[A-Za-z0-9_-][A-Za-z0-9_.:-]{0,199}')
# The v1 credential is dot-delimited; scope names may contain dots, key IDs may not.
_KEY_ID = re.compile(r'[A-Za-z0-9_-][A-Za-z0-9_:-]{0,199}')


@dataclass(frozen=True)
class ProducerKey:
    key_id: str
    gateway: str
    profile: str
    secret: str = field(repr=False)

    @classmethod
    def load(cls, profile: str) -> ProducerKey:
        raw = get_secret_str('HERMES_CP_NOTIFICATION_PRODUCER_KEY')
        try:
            value = json.loads(raw or '{}')
            key = cls(**value)
        except (TypeError, ValueError):
            raise ValueError('notification producer credential missing or invalid') from None
        if not isinstance(key.key_id, str) or not _KEY_ID.fullmatch(key.key_id):
            raise ValueError('notification producer key ID invalid (dots are not supported)')
        if (key.profile != profile or not isinstance(key.secret, str) or len(key.secret) < 32
                or any(not isinstance(v, str) or not _NAME.fullmatch(v)
                       for v in (key.key_id, key.gateway, key.profile))):
            raise ValueError('notification producer credential scope mismatch')
        return key


def produce(client, *, action: Literal['subscribe', 'release'], session_id: str,
            profile: str, card_id: str, kind: str = 'notify', binding_id: str | None = None):
    key = ProducerKey.load(profile)
    if action not in ('subscribe', 'release') or kind not in ('notify', 'notify+wake', 'wake'):
        raise ValueError('invalid notification operation or kind')
    if any(not isinstance(v, str) or not _NAME.fullmatch(v) for v in (session_id, card_id)):
        raise ValueError('exact session_id and card_id required')
    identity = dict(gateway=key.gateway, profile=key.profile, session_id=session_id,
                    card_id=card_id, kind=kind)
    canonical = json.dumps(identity, sort_keys=True, separators=(',', ':')).encode()
    identity['binding_id'] = binding_id or 'nb-' + hashlib.sha256(canonical).hexdigest()
    if not _NAME.fullmatch(identity['binding_id']):
        raise ValueError('invalid notification binding_id')
    claims = json.dumps({**identity, 'action': action}, sort_keys=True, separators=(',', ':')).encode()
    payload = base64.urlsafe_b64encode(claims).decode().rstrip('=')
    message = f'v1.{key.key_id}.{payload}'
    signature = hmac.new(key.secret.encode(), message.encode(), hashlib.sha256).hexdigest()
    result = client._request('POST', f'/v1/cards/{urllib.parse.quote(card_id, safe="")}/notification-bindings/{action}',
                             body=identity, notification_credential=message + '.' + signature)
    binding = result.get('binding', {})
    if (result.get('ok') is not True or any(binding.get(k) != v for k, v in identity.items())
            or type(binding.get('released')) is not bool
            or binding.get('evidence_source') != 'authenticated_gateway_v1'
            or (action == 'release' and binding['released'] is not True)):
        raise ValueError('notification producer acknowledgement mismatch')
    return result
