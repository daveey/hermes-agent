"""Tests for local-gateway mismatch guard and titled-session creation policy forwarding. [daveey]"""
from __future__ import annotations

import io
import json
import types

import pytest

from hermes_cli import gateway_session_store as gss
from hermes_cli import local_gateway_guard as guard
from hermes_cli import main as main_mod


def _write_registry(home, doc):
    path = home / "gateway-connections.json"
    path.write_text(json.dumps(doc), encoding="utf-8")
    return path


class TestLocalGatewayGuard:
    def test_no_warning_when_registry_missing(self, tmp_path, monkeypatch):
        monkeypatch.setenv("HERMES_HOME", str(tmp_path))
        monkeypatch.delenv("HERMES_ALLOW_LOCAL_GATEWAY", raising=False)
        monkeypatch.delenv("HERMES_SESSION_SOURCE", raising=False)
        assert guard.remote_gateway_warning(source="cli") is None

    def test_warns_when_primary_is_remote_ssh_hub(self, tmp_path, monkeypatch):
        monkeypatch.setenv("HERMES_HOME", str(tmp_path))
        monkeypatch.delenv("HERMES_ALLOW_LOCAL_GATEWAY", raising=False)
        monkeypatch.delenv("HERMES_SESSION_SOURCE", raising=False)
        _write_registry(tmp_path, {
            "version": 2,
            "primary": "hermes-hub",
            "launchMode": "primary",
            "lastUsed": "local",
            "connections": [
                {"id": "local", "kind": "local", "label": "This device"},
                {
                    "id": "hermes-hub",
                    "kind": "ssh",
                    "label": "hub (EC2)",
                    "host": "100.104.201.88",
                    "user": "ubuntu",
                },
            ],
        })
        buf = io.StringIO()
        msg = guard.warn_if_remote_gateway_primary(source="cli", stream=buf)
        assert msg is not None
        assert "hub (EC2)" in msg
        assert "ubuntu@100.104.201.88" in msg
        assert "HERMES_ALLOW_LOCAL_GATEWAY=1" in msg
        assert buf.getvalue().strip() == msg

    def test_respects_last_used_launch_mode(self, tmp_path, monkeypatch):
        monkeypatch.setenv("HERMES_HOME", str(tmp_path))
        monkeypatch.delenv("HERMES_ALLOW_LOCAL_GATEWAY", raising=False)
        monkeypatch.delenv("HERMES_SESSION_SOURCE", raising=False)
        _write_registry(tmp_path, {
            "version": 2,
            "primary": "hermes-hub",
            "launchMode": "last-used",
            "lastUsed": "local",
            "connections": [
                {"id": "local", "kind": "local", "label": "This device"},
                {"id": "hermes-hub", "kind": "ssh", "label": "hub (EC2)", "host": "100.104.201.88"},
            ],
        })
        assert guard.remote_gateway_warning(source="cli") is None

    def test_silenced_by_env_or_automation_source(self, tmp_path, monkeypatch):
        monkeypatch.setenv("HERMES_HOME", str(tmp_path))
        monkeypatch.delenv("HERMES_SESSION_SOURCE", raising=False)
        _write_registry(tmp_path, {
            "version": 2,
            "primary": "hermes-hub",
            "launchMode": "primary",
            "lastUsed": "hermes-hub",
            "connections": [
                {"id": "local", "kind": "local", "label": "This device"},
                {"id": "hermes-hub", "kind": "ssh", "label": "hub (EC2)", "host": "100.104.201.88"},
            ],
        })
        assert guard.remote_gateway_warning(source="tool") is None
        assert guard.remote_gateway_warning(source="oneshot") is None
        monkeypatch.setenv("HERMES_SESSION_SOURCE", "kanban")
        assert guard.remote_gateway_warning(source="cli") is None
        monkeypatch.delenv("HERMES_SESSION_SOURCE", raising=False)
        monkeypatch.setenv("HERMES_ALLOW_LOCAL_GATEWAY", "1")
        assert guard.remote_gateway_warning(source="cli") is None

    def test_ignores_corrupt_registry(self, tmp_path, monkeypatch):
        monkeypatch.setenv("HERMES_HOME", str(tmp_path))
        monkeypatch.delenv("HERMES_ALLOW_LOCAL_GATEWAY", raising=False)
        (tmp_path / "gateway-connections.json").write_text("{not valid json", encoding="utf-8")
        assert guard.remote_gateway_warning(source="cli") is None

    def test_create_titled_session_emits_warning_on_stderr(self, tmp_path, monkeypatch, capsys):
        monkeypatch.setenv("HERMES_HOME", str(tmp_path))
        monkeypatch.delenv("HERMES_ALLOW_LOCAL_GATEWAY", raising=False)
        monkeypatch.delenv("HERMES_SESSION_SOURCE", raising=False)
        _write_registry(tmp_path, {
            "version": 2,
            "primary": "hermes-hub",
            "launchMode": "primary",
            "lastUsed": "hermes-hub",
            "connections": [
                {"id": "local", "kind": "local", "label": "This device"},
                {
                    "id": "hermes-hub",
                    "kind": "ssh",
                    "label": "hub (EC2)",
                    "host": "100.104.201.88",
                    "user": "ubuntu",
                },
            ],
        })

        class _FakeStore:
            def client_env(self):
                return {}

            def call(self, _method, **_params):
                return {"stored_session_id": "local-" + "e" * 64}

        monkeypatch.setattr(gss, "session_store", lambda: _FakeStore())
        sid = gss.create_titled_session("Paintbot PW", source="cli")
        assert sid == "local-" + "e" * 64
        captured = capsys.readouterr()
        assert captured.out == ""
        assert "hub (EC2)" in captured.err
        assert "ubuntu@100.104.201.88" in captured.err


class TestTitledSessionCreatePolicyForwarding:
    def test_create_titled_session_forwards_policy_row_cwd_and_visible(self, tmp_path, monkeypatch):
        monkeypatch.setenv("HERMES_HOME", str(tmp_path))
        monkeypatch.delenv("HERMES_YOLO_MODE", raising=False)
        calls = []

        class _FakeStore:
            def client_env(self):
                return {}

            def call(self, method, **params):
                calls.append((method, params))
                return {"stored_session_id": "local-" + "b" * 64}

        monkeypatch.setattr(gss, "session_store", lambda: _FakeStore())
        project = tmp_path / "proj"
        project.mkdir()
        sid = gss.create_titled_session(
            "Paintbot PW",
            source="cli",
            launch={
                "model": "gemini-4-neon",
                "provider": "gemini",
                "reasoning": "high",
                "yolo": True,
                "toolsets": ["terminal", "file"],
            },
            row_cwd=str(project.resolve()),
            visible=True,
        )
        assert sid == "local-" + "b" * 64
        method, params = calls[-1]
        assert method == "session.create"
        assert params["title"] == "Paintbot PW"
        assert params["model"] == "gemini-4-neon"
        assert params["provider"] == "gemini"
        assert params["reasoning"] == "high"
        assert params["yolo"] is True
        assert params["toolsets"] == ["terminal", "file"]
        assert params["row_cwd"] == str(project.resolve())
        assert params["hidden"] is False

    def test_resolve_continue_arg_forwards_launch_flags_and_in_dir(self, tmp_path, monkeypatch):
        monkeypatch.setenv("HERMES_HOME", str(tmp_path))
        project = tmp_path / "repo"
        project.mkdir()
        monkeypatch.setattr(main_mod, "_resolve_session_by_name_or_id", lambda _name: None)
        captured = {}

        def _fake_create(title, source=None, **kwargs):
            captured["title"] = title
            captured["source"] = source
            captured["kwargs"] = kwargs
            return "local-" + "c" * 64

        monkeypatch.setattr(gss, "create_titled_session", _fake_create)
        args = types.SimpleNamespace(
            continue_last="Campaign X",
            resume=None,
            create_if_missing=True,
            source=None,
            in_dir=str(project),
            model="gemini-4-neon",
            provider="gemini",
            reasoning="high",
            yolo=True,
            visible=True,
        )
        main_mod._apply_in_dir(args)
        main_mod._resolve_continue_arg(args, use_tui=False)
        assert args.resume == "local-" + "c" * 64
        assert captured["title"] == "Campaign X"
        assert captured["kwargs"]["row_cwd"] == str(project.resolve())
        assert captured["kwargs"]["visible"] is True
        assert captured["kwargs"]["launch"] == {
            "model": "gemini-4-neon",
            "provider": "gemini",
            "reasoning": "high",
            "yolo": True,
        }

    def test_resolve_continue_arg_handles_relative_in_dir_after_chdir(self, tmp_path, monkeypatch):
        monkeypatch.setenv("HERMES_HOME", str(tmp_path))
        monkeypatch.chdir(tmp_path)
        sub = tmp_path / "nested"
        sub.mkdir()
        monkeypatch.setattr(main_mod, "_resolve_session_by_name_or_id", lambda _name: None)
        captured = {}

        def _fake_create(title, source=None, **kwargs):
            captured["kwargs"] = kwargs
            return "local-" + "d" * 64

        monkeypatch.setattr(gss, "create_titled_session", _fake_create)
        args = types.SimpleNamespace(
            continue_last="Rel Campaign",
            resume=None,
            create_if_missing=True,
            source=None,
            in_dir="nested",
        )
        main_mod._apply_in_dir(args)
        main_mod._resolve_continue_arg(args, use_tui=False)
        assert captured["kwargs"]["row_cwd"] == str(sub.resolve())

    def test_silenced_when_remote_gateway_url_env_set(self, tmp_path, monkeypatch):
        monkeypatch.setenv("HERMES_HOME", str(tmp_path))
        monkeypatch.delenv("HERMES_ALLOW_LOCAL_GATEWAY", raising=False)
        monkeypatch.delenv("HERMES_SESSION_SOURCE", raising=False)
        _write_registry(tmp_path, {
            "version": 2,
            "primary": "hermes-hub",
            "launchMode": "primary",
            "lastUsed": "hermes-hub",
            "connections": [
                {"id": "local", "kind": "local", "label": "This device"},
                {"id": "hermes-hub", "kind": "ssh", "label": "hub (EC2)", "host": "100.104.201.88", "user": "ubuntu"},
            ],
        })
        monkeypatch.setenv("HERMES_TUI_GATEWAY_URL", "ws://100.104.201.88:9148")
        assert guard.remote_gateway_warning(source="cli") is None

    def test_remote_url_entry_strips_userinfo_credentials(self, tmp_path, monkeypatch):
        monkeypatch.setenv("HERMES_HOME", str(tmp_path))
        monkeypatch.delenv("HERMES_ALLOW_LOCAL_GATEWAY", raising=False)
        monkeypatch.delenv("HERMES_SESSION_SOURCE", raising=False)
        monkeypatch.delenv("HERMES_TUI_GATEWAY_URL", raising=False)
        _write_registry(tmp_path, {
            "version": 2,
            "primary": "cloud-box",
            "launchMode": "primary",
            "lastUsed": "cloud-box",
            "connections": [
                {"id": "local", "kind": "local", "label": "This device"},
                {
                    "id": "cloud-box",
                    "kind": "remote",
                    "label": "Cloud Box",
                    "url": "https://alice:topsecret@hub.example.com:8443/api",
                },
            ],
        })
        msg = guard.remote_gateway_warning(source="cli")
        assert msg is not None
        assert "Cloud Box" in msg
        assert "hub.example.com:8443" in msg
        assert "alice" not in msg
        assert "topsecret" not in msg

    def test_titled_create_kwargs_empty_for_plain_parser_args_and_preserves_zero_max_turns(self):
        from hermes_cli._parser import build_top_level_parser

        parser, _subparsers, _chat_parser = build_top_level_parser()
        plain = parser.parse_args(["chat", "-c", "X", "--create-if-missing", "--source", "tool", "-q", "hi"])
        assert gss.titled_create_kwargs(plain) == {}

        zero = parser.parse_args(["chat", "-c", "X", "--create-if-missing", "--max-turns", "0", "-m", "gemini-4-neon"])
        kw = gss.titled_create_kwargs(zero)
        assert kw == {"launch": {"model": "gemini-4-neon", "max_turns": 0}}

    def test_create_titled_session_policy_passes_check_resume_launch(self, tmp_path, monkeypatch):
        monkeypatch.setenv("HERMES_HOME", str(tmp_path))
        monkeypatch.delenv("HERMES_ALLOW_LOCAL_GATEWAY", raising=False)
        launch = {
            "model": "gemini-4-neon",
            "provider": "gemini",
            "reasoning": "high",
            "max_turns": 0,
            "toolsets": ["terminal", "file"],
            "yolo": True,
        }
        policy = gss._creation_policy(launch)
        snapshot = {"info": {"launch_request": policy, "cwd": str(tmp_path)}}
        gss._check_resume_launch(launch, snapshot)
