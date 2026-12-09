"""Retained identity/encoding helpers must not import a database backend."""
import subprocess
import sys
from pathlib import Path

import pytest

from persistence.authority.receipt_codec import _policy_target


def test_retained_codecs_import_without_any_sqlite_backend():
    code = '''
import builtins
real = builtins.__import__
def guarded(name, *args, **kwargs):
    if name == 'sqlite3' or name.startswith('sqlite3.') or name.startswith('tests._fixtures.persistence_sqlite'):
        raise AssertionError('backend imported: ' + name)
    return real(name, *args, **kwargs)
builtins.__import__ = guarded
from persistence.authority import metadata_keys, identity_keys, receipt_codec
from persistence.conversation import message_rules
from persistence.gateway.route_fences import route_fence_key
assert metadata_keys.POLICY_PREFIX == 'gateway.local_policy.v1:'
assert metadata_keys.API_BINDING_PREFIX == 'gateway.api.binding.v1.'
assert metadata_keys.API_DECLARED_PREFIX == 'gateway.api.conversation.v1.'
assert metadata_keys.LEGACY_PREFIX == 'gateway.local_legacy.v1:'
assert metadata_keys.RETIRED_PREFIX == 'gateway.retired_session.v1.'
assert metadata_keys.VIEWER_CLOSE_PREFIX == 'gateway.viewer_close.v1:'
assert metadata_keys.BINDING_PREFIX == 'gateway.history_control.v1.'
assert metadata_keys.DEFERRED_PICK_PREFIX == 'gateway.deferred_pick.v1.'
assert route_fence_key('other', 'sid') == 'gateway.retired_route.v1.other:sid'
assert identity_keys.cron_run_from_request('cron:job:execution') == ('job', 'execution')
assert message_rules.stamp_message_uid({})
'''
    result = subprocess.run([sys.executable, '-c', code], cwd=Path(__file__).resolve().parents[2],
                            capture_output=True, text=True, timeout=20, check=False)
    assert result.returncode == 0, result.stdout + result.stderr


@pytest.mark.parametrize(('raw', 'expected'), [
    ('{"entry":{"session_id":"sid"}}', 'sid'),
    ('{"entry":{"session_id":""}}', ''),
    ('{"entry":null}', None),
    ('{"entry":[]}', None),
    ('[]', None),
    ('invalid', None),
    (None, None),
])
def test_policy_target_retains_malformed_and_absent_receipt_semantics(raw, expected):
    assert _policy_target(raw) == expected
