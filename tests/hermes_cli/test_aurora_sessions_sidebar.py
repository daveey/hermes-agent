"""Regression tests for Aurora sidebar automated stamping, subagent scoping, and synthetic-source filtering."""

from __future__ import annotations

import httpx
import pytest
from tests._fixtures import local_stores

local_projects = local_stores.local_projects

from hermes_cli import aurora_sessions, projects_db
from hermes_constants import get_hermes_home
from hermes_cli.web_routers import profiles as profiles_router
from tui_gateway import server as gateway_server
from tests.hermes_cli._fake_aurora_cp import _FakeControlPlane, _sample_cp_session


@pytest.fixture
def fake_cp(monkeypatch, local_projects):
    cp = _FakeControlPlane()
    # This double implements sessions, not the projects SQL bridge. Keep the
    # unrelated project inventory explicitly disposable and profile-scoped.
    monkeypatch.setattr(projects_db, "projects_db_path", lambda: get_hermes_home() / "fixture-projects.db")
    monkeypatch.setenv("HERMES_AURORA_CP_URL", "http://127.0.0.1:1")
    client = httpx.Client(base_url="http://127.0.0.1:8780", transport=httpx.MockTransport(cp.handler))
    aurora_sessions.set_http_client_for_tests(client)
    monkeypatch.setenv("HERMES_AURORA_SESSIONS", "1")
    # Presentation tests retain the profile-label HTTP fixture explicitly. The
    # public physical reader/selector has its own loopback contract tests; this
    # fake has no original-cell or physical readiness implementation.
    def label_reader(path, *, read_only):
        from pathlib import Path
        from persistence.aurora import AuroraBackend
        from persistence_assembly import profile_scope
        from tests.persistence.aurora.legacy_wire import label_store

        backend = AuroraBackend(read_only=read_only)
        reader = label_store(backend, profile_scope(home=Path(path).parent), read_only=read_only)
        reader.close = backend.close
        return reader

    monkeypatch.setattr(profiles_router, "_open_session_db_at_path", label_reader)
    yield cp
    aurora_sessions.set_http_client_for_tests(None)
    client.close()

def _stub_profiles_annotations(monkeypatch) -> None:
    for ann in (
        "annotate_kanban_activity", "annotate_goal_activity", "annotate_cron_activity",
        "annotate_background_activity", "annotate_turn_activity", "annotate_subagent_activity",
        "annotate_review_wait",
    ):
        monkeypatch.setattr(profiles_router, ann, lambda rows, **kw: rows)


def test_web_router_sidebar_aurora_stamps_automated_and_filters_synthetic_sources(
    fake_cp, monkeypatch, tmp_path
):
    """Aurora sidebar fast-path must stamp ``automated`` per profile policy (including
    ``interactive_sources``, ``automated_sources``, and root ``sidebar_profiles``) and
    keep synthetic probe/test/scratch/tool/peer-mail/mr-preflight sources out of slices."""
    default_home = tmp_path / ".hermes"
    worker_home = default_home / "profiles" / "worker"
    optin_home = default_home / "profiles" / "optin"
    for home in (default_home, worker_home, optin_home):
        home.mkdir(parents=True)

    (default_home / "config.yaml").write_text(
        "sessions:\n"
        "  interactive_sources: [desktop, cli, tui]\n"
        "  automated_sources: [selfheal-replay]\n"
        "  sidebar_profiles: [default]\n",
        encoding="utf-8",
    )
    (worker_home / "config.yaml").write_text(
        "sessions:\n  automated_sources: ['*']\n", encoding="utf-8"
    )
    (optin_home / "config.yaml").write_text(
        "sessions:\n  automated_sources: []\n", encoding="utf-8"
    )

    def _add(sid: str, *, profile_name: str = "default", source: str = "desktop",
             created_source: str | None = None, parent_session_id: str | None = None):
        row = _sample_cp_session(sid, profile_name=profile_name, source=source)
        row["parent_session_id"] = parent_session_id
        if created_source is not None:
            row["created_source"] = created_source
            row["metadata"] = {**(row.get("metadata") or {}), "created_source": created_source}
        fake_cp.sessions[sid] = row

    _add("def-desktop", source="desktop", created_source="desktop")
    _add("def-local-human", source="local", created_source="desktop")
    _add("def-local-eval", source="local", created_source="eval")
    _add("def-telegram", source="telegram")
    _add("def-cron", source="cron")
    _add("worker-cli", profile_name="worker", source="cli")
    _add("worker-slack", profile_name="worker", source="slack")
    _add("optin-cli", profile_name="optin", source="cli")
    # Profile present in Aurora only (no local directory): root sidebar_profiles still flags it.
    _add("remote-bot-cli", profile_name="aurora-only-bot", source="cli")
    # Synthetic / probe / test / scratch / tool sources must stay out of recents & messaging.
    for sid, src in (
        ("syn-probe", "askeve-review-probe"),
        ("syn-test", "test"),
        ("syn-scratch", "scratch"),
        ("syn-tool", "tool"),
        ("syn-mail", "peer-mail"),
        ("syn-preflight", "mr-preflight"),
        ("syn-dispatch", "upkeep-dispatch"),
    ):
        _add(sid, source=src)

    monkeypatch.setattr(profiles_router, "_SIDEBAR_CACHE_TTL_SECONDS", 0.0)
    monkeypatch.setattr(
        profiles_router,
        "_profile_targets",
        lambda _label: [("default", default_home), ("worker", worker_home), ("optin", optin_home)],
    )
    _stub_profiles_annotations(monkeypatch)

    payload = profiles_router.get_profiles_sessions_sidebar(
        recents_profile="all", recents_limit=50, cron_limit=50, messaging_limit=50,
    )

    recents = {r["id"]: r["automated"] for r in payload["recents"]["sessions"]}
    messaging = {r["id"]: r["automated"] for r in payload["messaging"]["sessions"]}
    cron = {r["id"]: r["automated"] for r in payload["cron"]["sessions"]}

    assert recents == {
        "def-desktop": False,
        "def-local-human": False,
        "def-local-eval": True,
        "worker-cli": True,
        "optin-cli": False,
        "remote-bot-cli": True,
    }
    assert messaging == {"def-telegram": True, "worker-slack": True}
    assert cron == {"def-cron": True}
    for slice_name in ("recents", "cron", "messaging"):
        assert all(isinstance(r.get("automated"), bool) for r in payload[slice_name]["sessions"])


def test_web_router_sidebar_aurora_excludes_synthetic_without_config_and_honors_show_subagents(
    fake_cp, monkeypatch, tmp_path
):
    """Without explicit interactive_sources/automated_sources, synthetic sources stay out of
    Aurora sidebar slices while sessions.show_subagents widens recents only for opted-in profiles."""
    default_home = tmp_path / ".hermes"
    worker_home = default_home / "profiles" / "worker"
    default_home.mkdir(parents=True)
    worker_home.mkdir(parents=True)
    (default_home / "config.yaml").write_text("{}\n", encoding="utf-8")
    (worker_home / "config.yaml").write_text(
        "sessions:\n  show_subagents: true\n", encoding="utf-8"
    )

    def _add(sid: str, *, profile_name: str = "default", source: str = "desktop",
             parent_session_id: str | None = None):
        row = _sample_cp_session(sid, profile_name=profile_name, source=source)
        row["parent_session_id"] = parent_session_id
        fake_cp.sessions[sid] = row

    _add("def-desk", source="desktop")
    _add("def-sub", source="subagent", parent_session_id="def-desk")
    _add("def-tg", source="telegram")
    _add("def-cron", source="cron")
    _add("worker-desk", profile_name="worker", source="desktop")
    _add("worker-sub", profile_name="worker", source="subagent", parent_session_id="worker-desk")
    for sid, src in (
        ("syn-probe", "askeve-review-probe"),
        ("syn-test", "test"),
        ("syn-scratch", "scratch"),
        ("syn-tool", "tool"),
        ("syn-mail", "peer-mail"),
        ("syn-preflight", "mr-preflight"),
    ):
        _add(sid, source=src)

    monkeypatch.setattr(profiles_router, "_SIDEBAR_CACHE_TTL_SECONDS", 0.0)
    monkeypatch.setattr(
        profiles_router,
        "_profile_targets",
        lambda _label: [("default", default_home), ("worker", worker_home)],
    )
    _stub_profiles_annotations(monkeypatch)

    payload = profiles_router.get_profiles_sessions_sidebar(
        recents_profile="all",
        recents_exclude="cron,subagent",
        messaging_exclude="cli,cron,desktop",
    )

    assert {r["id"]: r["automated"] for r in payload["recents"]["sessions"]} == {
        "def-desk": False,
        "worker-desk": False,
        "worker-sub": False,
    }
    assert {r["id"]: r["automated"] for r in payload["messaging"]["sessions"]} == {"def-tg": False}
    assert {r["id"]: r["automated"] for r in payload["cron"]["sessions"]} == {"def-cron": False}


def test_projects_tree_aurora_primary_stamps_automated_and_excludes_synthetic_sources(
    fake_cp, monkeypatch, tmp_path
):
    """Aurora-primary /api/profiles/projects/tree excludes synthetic sources by default
    and stamps ``automated`` per profile policy."""

    monkeypatch.setenv("HERMES_AURORA_PRIMARY", "1")
    default_home = tmp_path / ".hermes"
    worker_home = default_home / "profiles" / "worker"
    default_home.mkdir(parents=True)
    worker_home.mkdir(parents=True)
    monkeypatch.setenv("HERMES_HOME", str(default_home))
    monkeypatch.setattr(gateway_server, "_annotate_tree_activity", lambda rows: rows)
    (default_home / "config.yaml").write_text("{}\n", encoding="utf-8")
    (worker_home / "config.yaml").write_text(
        "sessions:\n  automated_sources: ['*']\n", encoding="utf-8"
    )

    for sid, prof, src in (
        ("def-desk", "default", "desktop"),
        ("worker-cli", "worker", "cli"),
        ("syn-probe", "default", "askeve-review-probe"),
        ("syn-test", "default", "test"),
        ("syn-scratch", "default", "scratch"),
        ("syn-tool", "default", "tool"),
        ("syn-mail", "default", "peer-mail"),
        ("syn-preflight", "default", "mr-preflight"),
        ("syn-custom-probe", "default", "nightly-probe"),
    ):
        row = _sample_cp_session(sid, profile_name=prof, source=src)
        row["cwd"] = None
        fake_cp.sessions[sid] = row

    monkeypatch.setattr(profiles_router, "_SIDEBAR_CACHE_TTL_SECONDS", 0.0)
    monkeypatch.setattr(
        profiles_router,
        "_profile_targets",
        lambda _label: [("default", default_home), ("worker", worker_home)],
    )

    tree = profiles_router.get_profiles_projects_tree(preview_limit=50)
    assert tree["errors"] == []
    assert set(tree["scoped_session_ids"]) == {"def-desk", "worker-cli"}
    flags = {s["id"]: s["automated"] for p in tree["projects"] for s in p.get("previewSessions") or []}
    assert flags == {"def-desk": False, "worker-cli": True}


def test_web_router_sidebar_aurora_isolates_profile_specific_interactive_sources(
    fake_cp, monkeypatch, tmp_path
):
    """Under recents_profile="all", one profile opting a non-canonical source into
    ``sessions.interactive_sources`` must NOT leak that source from other profiles."""
    default_home = tmp_path / ".hermes"
    worker_home = default_home / "profiles" / "worker"
    default_home.mkdir(parents=True)
    worker_home.mkdir(parents=True)
    (default_home / "config.yaml").write_text("{}\n", encoding="utf-8")
    (worker_home / "config.yaml").write_text(
        "sessions:\n  interactive_sources: [desktop, peer-mail]\n", encoding="utf-8"
    )

    for sid, prof, src in (
        ("default-desk", "default", "desktop"),
        ("default-mail", "default", "peer-mail"),
        ("worker-desk", "worker", "desktop"),
        ("worker-mail", "worker", "peer-mail"),
    ):
        fake_cp.sessions[sid] = _sample_cp_session(sid, profile_name=prof, source=src)

    monkeypatch.setattr(profiles_router, "_SIDEBAR_CACHE_TTL_SECONDS", 0.0)
    monkeypatch.setattr(
        profiles_router,
        "_profile_targets",
        lambda _label: [("default", default_home), ("worker", worker_home)],
    )
    _stub_profiles_annotations(monkeypatch)

    all_payload = profiles_router.get_profiles_sessions_sidebar(
        recents_profile="all", recents_limit=20,
    )
    assert {r["id"]: r["automated"] for r in all_payload["recents"]["sessions"]} == {
        "default-desk": False,
        "worker-desk": False,
        "worker-mail": False,
    }
    assert all_payload["recents"]["profiles_truncated"] == {"default": False, "worker": False}

    worker_payload = profiles_router.get_profiles_sessions_sidebar(
        recents_profile="worker", recents_limit=20,
    )
    assert {r["id"]: r["automated"] for r in worker_payload["recents"]["sessions"]} == {
        "worker-desk": False,
        "worker-mail": False,
    }


def test_web_router_sidebar_aurora_subagents_do_not_starve_limit_or_inflate_truncation(
    fake_cp, monkeypatch, tmp_path
):
    """Under recents_profile="all", unopted profiles' subagent rows must not consume global
    recents LIMIT slots or inflate profiles_truncated when another profile sets show_subagents."""
    default_home = tmp_path / ".hermes"
    worker_home = default_home / "profiles" / "worker"
    default_home.mkdir(parents=True)
    worker_home.mkdir(parents=True)
    (default_home / "config.yaml").write_text("{}\n", encoding="utf-8")
    (worker_home / "config.yaml").write_text(
        "sessions:\n  show_subagents: true\n", encoding="utf-8"
    )

    def _add(sid: str, *, profile_name: str, source: str, ts: str, parent: str | None = None):
        row = _sample_cp_session(sid, profile_name=profile_name, source=source)
        row["parent_session_id"] = parent
        row["last_activity_at"] = ts
        row["started_at"] = ts
        fake_cp.sessions[sid] = row

    # Default has 2 older real chats + 5 brand-new subagent rows (> recents_limit=3).
    _add("def-desk-1", profile_name="default", source="desktop", ts="2026-11-30T08:01:00+00:00")
    _add("def-desk-2", profile_name="default", source="desktop", ts="2026-11-30T08:02:00+00:00")
    for idx in range(5):
        _add(
            f"def-sub-{idx}",
            profile_name="default",
            source="subagent",
            ts=f"2026-11-30T09:0{idx}:00+00:00",
            parent="def-desk-2",
        )
    # Worker opted into show_subagents and has 1 desktop chat + 1 recent subagent row.
    _add("worker-desk", profile_name="worker", source="desktop", ts="2026-11-30T08:00:00+00:00")
    _add(
        "worker-sub",
        profile_name="worker",
        source="subagent",
        ts="2026-11-30T08:03:00+00:00",
        parent="worker-desk",
    )

    monkeypatch.setattr(profiles_router, "_SIDEBAR_CACHE_TTL_SECONDS", 0.0)
    monkeypatch.setattr(
        profiles_router,
        "_profile_targets",
        lambda _label: [("default", default_home), ("worker", worker_home)],
    )
    _stub_profiles_annotations(monkeypatch)

    # Also exercise whitespace-padded CSV exclude values.
    payload = profiles_router.get_profiles_sessions_sidebar(
        recents_profile="all",
        recents_limit=3,
        recents_exclude="cron, subagent",
        messaging_exclude="cli, desktop",
    )
    ids = [r["id"] for r in payload["recents"]["sessions"]]
    # Top 3 by recency: worker-sub (08:03), def-desk-2 (08:02), def-desk-1 (08:01).
    # None of default's 5 newer subagent rows (09:00..09:04) leaked or starved default's chats!
    assert ids == ["worker-sub", "def-desk-2", "def-desk-1"]
    assert payload["recents"]["profiles_truncated"] == {"default": False, "worker": False}


def test_aurora_outcome_muted_stamps_and_endpoints_parity(fake_cp, monkeypatch, tmp_path):
    """Sidebar, project tree, stamps, outcome, and mute routes preserve Aurora outcome and muted."""
    import asyncio
    from hermes_cli.web_models import SessionMute
    from hermes_cli.web_routers import sessions as sessions_router

    monkeypatch.setenv("HERMES_AURORA_PRIMARY", "1")
    default_home = tmp_path / ".hermes"
    default_home.mkdir(parents=True)
    monkeypatch.setenv("HERMES_HOME", str(default_home))
    monkeypatch.setattr(gateway_server, "_annotate_tree_activity", lambda rows: rows)
    (default_home / "config.yaml").write_text("{}\n", encoding="utf-8")

    done_outcome = {"status": {"kind": "done"}, "status_version": 4}
    decision_outcome = {"status": {"kind": "decision"}, "status_version": 7}

    row_done = _sample_cp_session("chat-done", profile_name="default", source="desktop")
    row_done["cwd"] = None
    row_done["outcome"] = done_outcome
    row_done.setdefault("metadata", {})["outcome"] = done_outcome
    row_done["muted"] = False
    fake_cp.sessions["chat-done"] = row_done

    row_dec = _sample_cp_session("chat-dec", profile_name="default", source="desktop")
    row_dec["cwd"] = None
    row_dec["outcome"] = decision_outcome
    row_dec.setdefault("metadata", {})["outcome"] = decision_outcome
    row_dec["muted"] = True
    fake_cp.sessions["chat-dec"] = row_dec

    monkeypatch.setattr(profiles_router, "_SIDEBAR_CACHE_TTL_SECONDS", 0.0)
    monkeypatch.setattr(
        profiles_router, "_profile_targets", lambda _label: [("default", default_home)],
    )
    _stub_profiles_annotations(monkeypatch)

    sidebar = profiles_router.get_profiles_sessions_sidebar(recents_profile="all")
    by_id = {r["id"]: r for r in sidebar["recents"]["sessions"]}
    assert by_id["chat-done"]["outcome"] == done_outcome
    assert by_id["chat-done"]["muted"] is False
    assert by_id["chat-dec"]["outcome"] == decision_outcome
    assert by_id["chat-dec"]["muted"] is True

    tree = profiles_router.get_profiles_projects_tree(preview_limit=20)
    tree_by_id = {
        s["id"]: s for p in tree["projects"] for s in (p.get("previewSessions") or [])
    }
    assert tree_by_id["chat-done"]["outcome"] == done_outcome
    assert tree_by_id["chat-done"]["muted"] is False
    assert tree_by_id["chat-dec"]["outcome"] == decision_outcome
    assert tree_by_id["chat-dec"]["muted"] is True

    stamps = profiles_router.get_profiles_session_stamps(ids="chat-done,chat-dec", profile="default")
    stamps_by_id = {r["id"]: r for r in stamps["sessions"]}
    assert stamps_by_id["chat-done"]["outcome"] == done_outcome
    assert stamps_by_id["chat-done"]["muted"] is False
    assert stamps_by_id["chat-dec"]["outcome"] == decision_outcome
    assert stamps_by_id["chat-dec"]["muted"] is True

    out_resp = asyncio.run(sessions_router.get_session_outcome_endpoint("chat-done", profile="default"))
    assert out_resp == {"session_id": "chat-done", "outcome": done_outcome}

    mute_resp = asyncio.run(
        sessions_router.mute_session_endpoint("chat-done", SessionMute(muted=True, profile="default"), None)
    )
    assert mute_resp["ok"] is True
    assert mute_resp["muted"] is True
    assert mute_resp["outcome"]["kind"] == "muted"


def test_aurora_sessions_read_timeout_default_and_list_sessions_retry(monkeypatch):
    monkeypatch.delenv("HERMES_AURORA_CP_TIMEOUT_S", raising=False)
    assert aurora_sessions._read_timeout() == 15.0
    monkeypatch.setenv("HERMES_AURORA_CP_TIMEOUT_S", "7.5")
    assert aurora_sessions._read_timeout() == 7.5

    # Verify list_sessions routes through _get_with_retry so transient keep-alive resets retry cleanly.
    attempts = {"n": 0}

    def _flaky_handler(request: httpx.Request) -> httpx.Response:
        attempts["n"] += 1
        if attempts["n"] == 1:
            raise httpx.RemoteProtocolError("Server disconnected without sending a response.")
        return httpx.Response(
            200,
            json={"sessions": [_sample_cp_session("s-retried")], "total": 1, "profile_totals": {"default": 1}},
        )

    flaky_client = httpx.Client(base_url="http://127.0.0.1:8780", transport=httpx.MockTransport(_flaky_handler))
    try:
        aurora_sessions.set_http_client_for_tests(None)
        monkeypatch.setattr(aurora_sessions, "_GET_RETRY_DELAYS_S", (0.0,))
        monkeypatch.setattr(aurora_sessions, "_get_client", lambda: flaky_client)
        monkeypatch.setattr(aurora_sessions, "_detach_stale_client", lambda _c: None)
        out = aurora_sessions.list_sessions(limit=5)
        assert attempts["n"] == 2
        assert [s["id"] for s in out["sessions"]] == ["s-retried"]
    finally:
        flaky_client.close()
