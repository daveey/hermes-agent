import sys

import pytest

from hermes_state import SessionDB


def test_sessions_export_md_writes_single_session(monkeypatch, tmp_path, capsys):
    import hermes_cli.main as main_mod

    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    path = tmp_path / "state.db"
    db = SessionDB(db_path=path)
    sid = "20260706_123456_abcd1234"
    db.create_session(sid, "cli")
    db.set_session_title(sid, "Export CLI Test")
    db.append_message(sid, "user", "hello")
    db.close()
    before = path.read_bytes()
    monkeypatch.setattr(sys, "argv", [
        "hermes", "sessions", "export", "--format", "md",
        "--session-id", "20260706_123456", str(tmp_path / "exports"),
    ])

    main_mod.main()

    output = capsys.readouterr().out
    files = list((tmp_path / "exports").glob("*.md"))
    assert len(files) == 1
    text = files[0].read_text(encoding="utf-8")
    assert "# Export CLI Test" in text
    assert "hello" in text
    assert path.read_bytes() == before
    assert "Exported 1 session" in output
    assert "1 message" in output
    assert str(files[0]) in output


def test_sessions_export_verified_delete_keeps_file(monkeypatch, tmp_path, capsys):
    import hermes_cli.main as main_mod
    from hermes_cli.session_export_md import verify_export_file

    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    path = tmp_path / "state.db"
    db = SessionDB(db_path=path)
    db.create_session("delete-me", "cli")
    db.append_message("delete-me", "user", "retain this exported payload")
    original = db.export_session("delete-me")
    assert original is not None
    db.close()
    monkeypatch.setattr(sys, "argv", [
        "hermes", "sessions", "export", "--format", "md",
        "--session-id", "delete-me", "--delete-after-verified", "--yes",
        str(tmp_path / "exports"),
    ])

    main_mod.main()

    files = list((tmp_path / "exports").glob("*.md"))
    assert len(files) == 1
    assert verify_export_file(files[0], original)[0]
    db = SessionDB(db_path=path, read_only=True)
    try:
        assert db.get_session("delete-me") is None
    finally:
        db.close()
    assert "Deleted exported session" in capsys.readouterr().out


@pytest.mark.parametrize("fmt", ["md", "qmd"])
def test_sessions_export_unsupported_guarded_delete_keeps_file_and_session(monkeypatch, tmp_path, capsys, fmt):
    import hermes_cli.main as main_mod
    from hermes_cli.session_export_md import verify_export_file

    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    path = tmp_path / "state.db"
    with SessionDB(db_path=path) as db:
        db.create_session("keep-me", "cli")
        db.append_message("keep-me", "user", "retain this exported payload")
        original = db.export_session("keep-me", include_compacted=True)
    assert original is not None
    delete_calls = []

    def unsupported_delete(self, session_id, **kwargs):
        delete_calls.append((session_id, kwargs))
        raise NotImplementedError("Aurora snapshot-guarded delete requires a transactional control-plane endpoint")

    monkeypatch.setattr(SessionDB, "delete_session", unsupported_delete)
    monkeypatch.setattr(sys, "argv", [
        "hermes", "sessions", "export", "--format", fmt,
        "--session-id", "keep-me", "--delete-after-verified", "--yes",
        str(tmp_path / "exports"),
    ])

    with pytest.raises(SystemExit) as error:
        main_mod.main()

    assert error.value.code == 1
    assert len(delete_calls) == 1  # Never retry without transactional snapshot protection.
    session_id, kwargs = delete_calls[0]
    assert session_id == "keep-me"
    assert kwargs["expected_delete_ids"] == ["keep-me"]
    assert kwargs["expected_display_messages"] == {"keep-me": original["messages"]}
    assert kwargs["exclude_active_write_guards"] is True
    files = list((tmp_path / "exports").glob(f"*.{fmt}"))
    assert len(files) == 1
    assert verify_export_file(files[0], original)[0]
    with SessionDB(db_path=path, read_only=True) as db:
        assert db.export_session("keep-me", include_compacted=True) == original
    output = capsys.readouterr()
    assert "Exported 1 session" in output.out
    assert "Exported, but not deleted" in output.out
    assert "Aurora snapshot-guarded delete requires a transactional control-plane endpoint" in output.out
    assert "Deleted exported session" not in output.out
    assert "Traceback" not in output.out + output.err


def test_sessions_export_redact_scrubs_secrets(monkeypatch, tmp_path):
    """Redaction affects the exported file, never the stored transcript."""
    import hermes_cli.main as main_mod

    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    secret = "sk-proj-Zz12345678901234567890123456789012345678"
    path = tmp_path / "state.db"
    db = SessionDB(db_path=path)
    db.create_session("s1", "cli")
    db.append_message("s1", "tool", f"api key: {secret}", tool_name="terminal")
    db.close()
    before = path.read_bytes()
    monkeypatch.setattr(sys, "argv", [
        "hermes", "sessions", "export", "--format", "md",
        "--session-id", "s1", "--redact", str(tmp_path / "exports"),
    ])

    main_mod.main()

    files = list((tmp_path / "exports").glob("*.md"))
    assert len(files) == 1
    text = files[0].read_text(encoding="utf-8")
    assert secret not in text
    assert "api key:" in text
    assert path.read_bytes() == before
