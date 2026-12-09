"""Production external-file conveniences must not acquire SQLite engines.

Historical snapshot/extraction contracts have opt-in fixtures in their old unit
files. These controls intentionally do not install those fixtures.
"""
from pathlib import Path

import pytest


def test_external_database_operations_refuse_without_opening_an_engine(tmp_path, monkeypatch):
    import sqlite3
    from browser.real_profile_logins import read_login_metadata
    from browser.session_real_profile import _snapshot_cookie_rows
    from hermes_cli.browser_connect import _copy_auth_file
    from tools.read_extract import ExtractionError, extract_document_text
    from agent.vault_store import VaultError

    def forbidden(*args, **kwargs):
        pytest.fail('production external operation attempted SQLite acquisition')
    monkeypatch.setattr(sqlite3, 'connect', forbidden)
    profile = tmp_path / 'profile'
    profile.mkdir()
    (profile / 'Default').mkdir()
    original = b'SQLite format 3\x00retained bytes'
    for name in ('Cookies', 'Login Data', 'Login Data For Account', 'Web Data'):
        source = profile / 'Default' / name
        source.write_bytes(original)
        destination = tmp_path / 'absent' / name
        assert 'retired' in _copy_auth_file(str(source), str(destination))
        assert not destination.exists()
        assert source.read_bytes() == original
    assert not (tmp_path / 'absent').exists()
    with pytest.raises(VaultError, match='retired'):
        read_login_metadata(str(profile))
    with pytest.raises(RuntimeError, match='retired'):
        _snapshot_cookie_rows(str(profile))
    for extension in ('.db', '.sqlite', '.sqlite3'):
        source = tmp_path / ('document' + extension)
        source.write_bytes(original)
        with pytest.raises(ExtractionError, match='retired'):
            extract_document_text(str(source))
        assert source.read_bytes() == original


def test_non_database_auth_artifacts_remain_copyable(tmp_path):
    from hermes_cli.browser_connect import _copy_auth_file

    source = tmp_path / 'Preferences'
    source.write_text('{"fixture": true}')
    destination = tmp_path / 'copy' / 'Preferences'
    assert _copy_auth_file(str(source), str(destination)) is None
    assert destination.read_bytes() == source.read_bytes()
