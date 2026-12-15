"""Startup must not hydrate unserved-profile historical routes."""
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest

from gateway.config import GatewayConfig, Platform
from gateway.session import SessionEntry, SessionStore


def _entry(key, platform=None):
    now = datetime.now()
    return SessionEntry(session_key=key, session_id=key + '-sid', created_at=now,
                        updated_at=now, platform=platform, chat_type='dm')


def _store(tmp_path):
    with patch.object(SessionStore, '_ensure_loaded'):
        return SessionStore(sessions_dir=tmp_path, config=GatewayConfig(multiplex_profiles=True))


@pytest.mark.parametrize('platform', [Platform.LOCAL, Platform.API_SERVER])
@pytest.mark.parametrize('has_platform', [True, False])
def test_receipt_routes_skip_origin_heal(tmp_path, platform, has_platform):
    store = _store(tmp_path)
    entry = _entry(f'agent:main:{platform.value}:dm:local-123', platform if has_platform else None)
    store._entries = {entry.session_key: entry}
    store._persistence_for_key = Mock(side_effect=AssertionError('eager store lookup'))
    store._heal_missing_origins(store._entries.values())
    store._persistence_for_key.assert_not_called()
    assert store._entries[entry.session_key] is entry
    assert entry.origin is None


@pytest.mark.parametrize('platform', [Platform.LOCAL, Platform.API_SERVER])
def test_served_receipt_routes_still_prune(tmp_path, platform):
    store = _store(tmp_path)
    entry = _entry(f'agent:main:{platform.value}:dm:local-123', platform)
    store._entries = {entry.session_key: entry}
    store._named_profile_for_key = Mock(return_value=None)
    db = SimpleNamespace(sessions=SimpleNamespace(get=Mock(return_value=SimpleNamespace(end_reason='closed'))))
    store._persistence_for_key = Mock(return_value=db)
    store._stale_entry_verdict = Mock(return_value='prune')
    store._drop_routes_locked = Mock()
    store._save = Mock()
    store._prune_stale_sessions_locked()
    db.sessions.get.assert_called_once_with(entry.session_id)
    store._drop_routes_locked.assert_called_once_with([entry.session_key])


def test_absent_named_profile_skips_store_and_warning(tmp_path, caplog):
    store = _store(tmp_path)
    entries = [_entry(f'agent:absent:slack:dm:{i}', Platform.SLACK) for i in range(100)]
    store._entries = {entry.session_key: entry for entry in entries}
    store._profile_home_for_key = Mock(return_value=None)
    store._persistence_for_key = Mock(side_effect=AssertionError('unserved profile read'))
    store._heal_missing_origins(entries)
    store._prune_stale_sessions_locked()
    store._persistence_for_key.assert_not_called()
    assert list(store._entries.values()) == entries
    assert 'no resolvable home' not in caplog.text


def test_absent_local_profile_skips_prune(tmp_path):
    store = _store(tmp_path)
    entry = _entry('agent:alpha:local:dm:local-1', Platform.LOCAL)
    store._entries = {entry.session_key: entry}
    store._profile_home_for_key = Mock(return_value=None)
    store._persistence_for_key = Mock(side_effect=AssertionError('unserved profile read'))
    store._heal_missing_origins([entry])
    store._prune_stale_sessions_locked()
    store._persistence_for_key.assert_not_called()
    assert store._entries[entry.session_key] is entry


def test_available_messaging_routes_still_heal_and_prune(tmp_path):
    store = _store(tmp_path)
    entry = _entry('agent:work:slack:dm:C1', Platform.SLACK)
    store._entries = {entry.session_key: entry}
    store._profile_home_for_key = Mock(return_value=tmp_path / 'work')
    healed = object()
    store._stored_origin = Mock(return_value=healed)
    db = SimpleNamespace(sessions=SimpleNamespace(get=Mock(return_value=SimpleNamespace(end_reason='closed'))))
    store._persistence_for_key = Mock(return_value=db)
    store._stale_entry_verdict = Mock(return_value='prune')
    store._drop_routes_locked = Mock()
    store._save = Mock()
    store._heal_missing_origins([entry])
    store._prune_stale_sessions_locked()
    assert entry.origin is healed
    db.sessions.get.assert_called_once_with(entry.session_id)
    store._drop_routes_locked.assert_called_once_with([entry.session_key])


def test_missing_home_is_reconsidered_after_provisioning(tmp_path):
    store = _store(tmp_path)
    entry = _entry('agent:work:slack:dm:C1', Platform.SLACK)
    store._profile_home_for_key = Mock(side_effect=[None, tmp_path / 'work'])
    store._stored_origin = Mock(return_value=object())
    store._heal_missing_origins([entry])
    store._stored_origin.assert_not_called()
    store._heal_missing_origins([entry])
    store._stored_origin.assert_called_once_with(entry)


def test_load_keeps_unserved_routes_without_conversation_reads(tmp_path):
    store = _store(tmp_path)
    entries = [_entry('agent:alpha:local:dm:local-1', Platform.LOCAL),
               _entry('agent:absent:slack:dm:C1', Platform.SLACK)]
    def load():
        store._entries = {entry.session_key: entry for entry in entries}
        return True
    store._load_routing_rows_locked = load
    store._import_legacy_sessions_json = Mock(return_value=0)
    store._profile_home_for_key = Mock(return_value=None)
    store._persistence_for_key = Mock(side_effect=AssertionError('startup conversation read'))
    store._ensure_loaded_locked()
    assert store._loaded
    assert list(store._entries.values()) == entries
    store._persistence_for_key.assert_not_called()
