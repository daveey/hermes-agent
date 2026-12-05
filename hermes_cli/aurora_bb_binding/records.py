"""Authenticated, bounded courier reads; never accept caller envelopes."""
from __future__ import annotations

import json
import math
import os
import re
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path


class BindingRefused(ValueError):
    """Controlled private binding protocol refusal."""


def name(value):
    return isinstance(value, str) and re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.-]{0,63}', value)


def unique(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise BindingRefused('courier_record_invalid')
        result[key] = value
    return result


def number(raw):
    value = float(raw)
    if not math.isfinite(value):
        raise BindingRefused('courier_record_invalid')
    return value


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None  # Never forward enrolled credentials to a redirect target.


class Records:
    def __init__(self):
        path = Path(os.environ.get('HERMES_MAIL_CONFIG') or Path.home() / '.config/hermes-mail/config.json')
        config = json.loads(path.read_text(encoding='utf-8-sig'))
        self.gateway = config.get('gateway')
        self.url = (config.get('hub_url') or config.get('url') or 'https://hub.dbloom.in').rstrip('/')
        parsed = urllib.parse.urlsplit(self.url)
        if (not name(self.gateway) or parsed.scheme != 'https' or not parsed.hostname
                or parsed.username or parsed.password or parsed.query or parsed.fragment):
            raise BindingRefused('hub_endpoint_invalid')
        self.key = (path.parent / 'gateway.key').read_text(encoding='utf-8-sig').strip()
        if not self.key or '\n' in self.key or '\r' in self.key:
            raise BindingRefused('hub_credential_invalid')
        self.opener = urllib.request.build_opener(NoRedirect())

    def read(self, request_id):
        if not isinstance(request_id, str) or not re.fullmatch(r'[A-Za-z0-9_-][A-Za-z0-9_.:-]{0,199}', request_id):
            raise BindingRefused('courier_request_id_invalid')
        req = urllib.request.Request(self.url + '/v2/sync/requests/' + urllib.parse.quote(request_id, safe=''),
              headers={'Authorization': 'Bearer ' + self.key}, method='GET')
        try:
            with self.opener.open(req, timeout=10) as response:
                raw = response.read(1024 * 1024 + 1)
        except urllib.error.HTTPError as exc:
            if exc.code == 404:
                raise BindingRefused('courier_record_missing') from None
            raise OSError('courier_record_unavailable') from None
        except (urllib.error.URLError, TimeoutError) as exc:
            raise OSError('courier_record_unavailable') from exc
        try:
            if len(raw) > 1024 * 1024:
                raise ValueError('oversized')
            body = json.loads(raw, object_pairs_hook=unique, parse_constant=number, parse_float=number)
            fields = {'id', 'from', 'to_gw', 'coll', 'key', 'action', 'args', 'base_version',
                      'state', 'claims', 'result', 'created_at', 'done_at'}
            record = body['request']
            if set(body) != {'request'} or not isinstance(record, dict) or not set(record) <= fields or record.get('id') != request_id:
                raise ValueError('shape')
        except (ValueError, KeyError, TypeError, UnicodeError, RecursionError):
            raise BindingRefused('courier_record_invalid') from None
        return record
