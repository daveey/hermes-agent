"""The sidebar's profile scope, across both endpoints that serve it.

Two behaviors that only show up with more than one profile on disk:

* ``/api/profiles/sessions/sidebar`` must answer to one scope for all three of
  its slices. Cron and messaging ignoring it is what made a concrete profile
  show another profile's Telegram threads and cronjobs (#65710, #42651,
  #70629).
* ``/api/profiles/projects/tree`` must build each profile's tree from that
  profile's own state.db AND its own projects.db, and hand back ids that can
  coexist in one list.
"""

import pytest


@pytest.fixture(autouse=True)
def _uncached_sidebar_endpoints(monkeypatch):
    """Both sidebar endpoints sit behind ``_sidebar_singleflight_cache`` (5s TTL). Every
    test here builds a fresh tmp profile set under the same default query params, so a warm
    entry would answer with another test's payload. TTL 0 makes each request cold."""
    from hermes_cli.web_routers import profiles as profiles_routes

    monkeypatch.setattr(profiles_routes, "_SIDEBAR_CACHE_TTL_SECONDS", 0.0)


@pytest.fixture
def profiles_on_disk(tmp_path, monkeypatch, _isolate_hermes_home):
    """An isolated default home plus one named profile, each with a state.db."""
    from hermes_cli import profiles
    from hermes_constants import get_hermes_home

    default_home = get_hermes_home()
    profiles_root = default_home / "profiles"
    worker_home = profiles_root / "worker"

    for home in (default_home, worker_home):
        home.mkdir(parents=True, exist_ok=True)
        (home / "config.yaml").write_text("{}\n", encoding="utf-8")

    monkeypatch.setattr(profiles, "_get_default_hermes_home", lambda: default_home)
    monkeypatch.setattr(profiles, "_get_profiles_root", lambda: profiles_root)

    return {"default": default_home, "worker": worker_home}


@pytest.fixture
def client(monkeypatch, profiles_on_disk):
    try:
        from starlette.testclient import TestClient
    except ImportError:
        pytest.skip("fastapi/starlette not installed")

    import hermes_state
    from hermes_cli.web_server import _SESSION_HEADER_NAME, _SESSION_TOKEN, app
    from hermes_constants import get_hermes_home

    monkeypatch.setattr(hermes_state, "DEFAULT_DB_PATH", get_hermes_home() / "state.db")
    c = TestClient(app)
    c.headers[_SESSION_HEADER_NAME] = _SESSION_TOKEN

    return c


def _seed_session(home, session_id, *, source, cwd=None, tokens=None, cost=None, pinned=False):
    """One session with a message, so it clears the sidebar's min_messages=1.

    ``cwd`` is what attaches it to a project — without one it lands in Home.
    ``tokens`` is an (input, output) pair; both it and ``cost`` are written
    straight to the row, the shape a finished turn leaves behind.
    """
    import sqlite3

    from hermes_state import SessionDB

    db = SessionDB(db_path=home / "state.db")
    try:
        db.create_session(session_id, source=source, cwd=str(cwd) if cwd else None)
        db.append_message(session_id=session_id, role="user", content="hi")
        if pinned:
            assert db.set_session_pinned(session_id, True)
    finally:
        db.close()

    if tokens is None and cost is None:
        return

    conn = sqlite3.connect(home / "state.db")
    try:
        conn.execute(
            "UPDATE sessions SET input_tokens = ?, output_tokens = ?, estimated_cost_usd = ? WHERE id = ?",
            (*(tokens or (0, 0)), cost or 0.0, session_id),
        )
        conn.commit()
    finally:
        conn.close()


def _seed_project(home, name, folder):
    from hermes_cli import projects_db

    with projects_db.connect_closing(db_path=home / "projects.db") as conn:
        return projects_db.create_project(conn, name=name, folders=[str(folder)])


def _slice_ids(payload, slice_name):
    return {row["id"] for row in payload[slice_name]["sessions"]}


class TestSidebarScope:

    def test_concrete_profile_sees_only_its_own_slices(self, client, profiles_on_disk):
        _seed_session(profiles_on_disk["default"], "default-chat", source="cli")
        _seed_session(profiles_on_disk["default"], "default-cron", source="cron")
        _seed_session(profiles_on_disk["default"], "default-telegram", source="telegram")
        _seed_session(profiles_on_disk["worker"], "worker-chat", source="cli")
        _seed_session(profiles_on_disk["worker"], "worker-cron", source="cron")
        _seed_session(profiles_on_disk["worker"], "worker-telegram", source="telegram")

        payload = client.get(
            "/api/profiles/sessions/sidebar",
            params={"recents_profile": "worker", "recents_exclude": "cron,telegram", "messaging_exclude": "cli,cron"},
        ).json()

        assert payload["errors"] == []
        assert _slice_ids(payload, "recents") == {"worker-chat"}
        # The bug: these two used to come back with the default profile's rows
        # folded in, whatever scope the sidebar asked for.
        assert _slice_ids(payload, "cron") == {"worker-cron"}
        assert _slice_ids(payload, "messaging") == {"worker-telegram"}

    def test_all_scope_still_spans_every_profile(self, client, profiles_on_disk):
        _seed_session(profiles_on_disk["default"], "default-telegram", source="telegram")
        _seed_session(profiles_on_disk["worker"], "worker-telegram", source="telegram")

        payload = client.get(
            "/api/profiles/sessions/sidebar",
            params={"recents_profile": "all", "messaging_exclude": "cli,cron"},
        ).json()

        assert _slice_ids(payload, "messaging") == {"default-telegram", "worker-telegram"}
        assert {row["profile"] for row in payload["messaging"]["sessions"]} == {"default", "worker"}


class TestAutomatedSessions:
    """[daveey] ``sessions.automated_sources`` stamps ``automated`` per profile on every sidebar
    payload (recents/messaging slices, the unified list, the project tree); unset = all False."""

    @pytest.fixture
    def seeded(self, profiles_on_disk):
        (profiles_on_disk["worker"] / "config.yaml").write_text(
            "sessions:\n  automated_sources: ['*']\n", encoding="utf-8")
        _seed_session(profiles_on_disk["worker"], "worker-chat", source="cli")
        _seed_session(profiles_on_disk["worker"], "worker-slack", source="slack")
        _seed_session(profiles_on_disk["default"], "default-chat", source="cli")
        return profiles_on_disk

    def test_sidebar_slices_flag_only_the_flagged_profile(self, client, seeded):
        payload = client.get(
            "/api/profiles/sessions/sidebar",
            params={"recents_profile": "all", "recents_exclude": "slack", "messaging_exclude": "cli,cron"},
        ).json()
        recents = {r["id"]: r["automated"] for r in payload["recents"]["sessions"]}
        messaging = {r["id"]: r["automated"] for r in payload["messaging"]["sessions"]}
        assert recents == {"worker-chat": True, "default-chat": False}
        assert messaging == {"worker-slack": True}

    def test_unified_list_flags_rows(self, client, seeded):
        rows = client.get("/api/profiles/sessions", params={"limit": 50}).json()["sessions"]
        assert {r["id"]: r["automated"] for r in rows} == {
            "worker-chat": True, "worker-slack": True, "default-chat": False}

    def test_listed_source_only(self, client, profiles_on_disk):
        (profiles_on_disk["worker"] / "config.yaml").write_text(
            "sessions:\n  automated_sources: [slack]\n", encoding="utf-8")
        _seed_session(profiles_on_disk["worker"], "worker-chat", source="cli")
        _seed_session(profiles_on_disk["worker"], "worker-slack", source="slack")
        rows = client.get("/api/profiles/sessions", params={"limit": 50}).json()["sessions"]
        assert {r["id"]: r["automated"] for r in rows} == {"worker-chat": False, "worker-slack": True}

    def test_project_tree_rows_flagged_per_profile(self, client, seeded):
        payload = client.get("/api/profiles/projects/tree", params={"preview_limit": 50}).json()
        assert payload["errors"] == []
        rows = {s["id"]: s["automated"] for p in payload["projects"] for s in p.get("previewSessions") or []}
        assert rows["worker-chat"] is True
        assert rows["default-chat"] is False

    def test_interactive_allowlist_flags_unlisted_sources_per_profile(self, client, profiles_on_disk):
        # [daveey] worker allowlists desktop only; a new eval source there is automated while the
        # default profile (no allowlist) keeps the same source visible.
        (profiles_on_disk["worker"] / "config.yaml").write_text(
            "sessions:\n  interactive_sources: [desktop]\n", encoding="utf-8")
        _seed_session(profiles_on_disk["worker"], "worker-desk", source="desktop")
        _seed_session(profiles_on_disk["worker"], "worker-eval", source="selfheal-replay")
        _seed_session(profiles_on_disk["default"], "default-eval", source="selfheal-replay")
        rows = client.get("/api/profiles/sessions", params={"limit": 50}).json()["sessions"]
        assert {r["id"]: r["automated"] for r in rows} == {
            "worker-desk": False, "worker-eval": True, "default-eval": False}
        tree = client.get("/api/profiles/projects/tree", params={"preview_limit": 50}).json()
        flags = {s["id"]: s["automated"] for p in tree["projects"] for s in p.get("previewSessions") or []}
        assert flags["worker-eval"] is True and flags["worker-desk"] is False
        assert flags["default-eval"] is False


    def test_root_sidebar_profiles_hides_unlisted_profile(self, client, profiles_on_disk):
        # [daveey] root sidebar_profiles: [default] -> the worker profile (no own policy) is
        # automated on every payload; the default profile stays visible.
        (profiles_on_disk["default"] / "config.yaml").write_text(
            "sessions:\n  sidebar_profiles: [default]\n", encoding="utf-8")
        _seed_session(profiles_on_disk["worker"], "worker-cli", source="cli")
        _seed_session(profiles_on_disk["default"], "default-cli", source="cli")
        rows = client.get("/api/profiles/sessions", params={"limit": 50}).json()["sessions"]
        assert {r["id"]: r["automated"] for r in rows} == {"worker-cli": True, "default-cli": False}
        one = client.get("/api/sessions", params={"profile": "worker", "limit": 5}).json()
        assert {r["id"]: r["automated"] for r in one["sessions"]} == {"worker-cli": True}

class TestCrossProfileProjectTree:

    def test_profile_sidebar_exclude_sources_hides_its_machine_sessions(self, client, profiles_on_disk):
        # A machine profile (an api_server backing another app) declares its traffic out of the
        # sidebar; the list applies to that profile's own rows only.
        (profiles_on_disk["worker"] / "config.yaml").write_text(
            "sessions:\n  sidebar_exclude_sources: [api_server]\n", encoding="utf-8")
        _seed_session(profiles_on_disk["worker"], "worker-api", source="api_server")
        _seed_session(profiles_on_disk["worker"], "worker-chat", source="cli")
        _seed_session(profiles_on_disk["default"], "default-api", source="api_server")

        payload = client.get("/api/profiles/projects/tree", params={"preview_limit": 50}).json()

        assert payload["errors"] == []
        ids = set(payload["scoped_session_ids"]) | {
            s["id"] for p in payload["projects"] for s in p.get("previewSessions") or []}
        assert "worker-api" not in ids
        assert {"worker-chat", "default-api"} <= ids

    def test_one_folder_worked_in_by_two_profiles_is_one_project(self, client, profiles_on_disk, tmp_path):
        # A folder is a folder no matter who opened it. Two profiles working the
        # same checkout is the normal case (that's the point of profiles), so it
        # heads ONE group carrying both their sessions — not one group each.
        shared = tmp_path / "repos" / "shared"
        shared.mkdir(parents=True)

        for name, home in profiles_on_disk.items():
            _seed_session(home, f"{name}-chat", source="cli", cwd=shared)
            _seed_project(home, "Shared", shared)

        payload = client.get("/api/profiles/projects/tree").json()

        assert payload["errors"] == []

        declared = [project for project in payload["projects"] if not project["isNoProject"]]
        assert [project["path"] for project in declared] == [str(shared)]
        assert declared[0]["sessionCount"] == 2

    def test_group_totals_add_up_the_sessions_the_group_counts(self, client, profiles_on_disk, tmp_path):
        # A header total is only meaningful if it covers exactly what the header
        # says it counts — a project's totals span every profile working it, the
        # same set `sessionCount` reports.
        shared = tmp_path / "repos" / "shared"
        shared.mkdir(parents=True)

        for name, home in profiles_on_disk.items():
            _seed_session(home, f"{name}-chat", source="cli", cwd=shared, tokens=(100, 20), cost=0.25)
            _seed_project(home, "Shared", shared)

        payload = client.get("/api/profiles/projects/tree").json()
        project = next(p for p in payload["projects"] if not p["isNoProject"])

        assert project["sessionCount"] == 2
        assert project["totalTokens"] == 240
        assert project["totalCostUsd"] == pytest.approx(0.5)

    def test_profile_usage_covers_sessions_past_the_window(self, client, profiles_on_disk):
        # The whole point of aggregating in SQL: the total must not be a sum of
        # whichever page the sidebar happens to have asked for.
        for index in range(3):
            _seed_session(
                profiles_on_disk["worker"], f"worker-{index}", source="cli", tokens=(10, 5), cost=1.5
            )

        payload = client.get(
            "/api/profiles/sessions/sidebar", params={"recents_profile": "all", "recents_limit": 1}
        ).json()

        assert payload["recents"]["profiles_usage"]["worker"] == {
            "cost_usd": pytest.approx(4.5),
            "tokens": 45,
        }

    def test_home_is_one_bucket_across_profiles(self, client, profiles_on_disk):
        # Every profile builds its own unowned-sessions bucket. Merging by id is
        # what keeps the sidebar from stacking N identical "Home" rows.
        for name, home in profiles_on_disk.items():
            _seed_session(home, f"{name}-chat", source="cli")

        payload = client.get("/api/profiles/projects/tree").json()

        homes = [project for project in payload["projects"] if project["isNoProject"]]
        assert len(homes) == 1
        assert homes[0]["sessionCount"] == 2

    def test_each_profile_contributes_its_own_projects_db(self, client, profiles_on_disk, tmp_path):
        """Proves the per-profile scoping, not just that two trees got merged.

        The builder reads projects.db, the repo-scan policy and the junk
        filters through ``get_hermes_home()``. If the fan-out failed to rebind
        it per profile, every tree would come back describing whichever home
        the process happens to be running as.
        """
        for name in profiles_on_disk:
            (tmp_path / "repos" / f"only-{name}").mkdir(parents=True)
            _seed_session(profiles_on_disk[name], f"{name}-chat", source="cli")
            _seed_project(profiles_on_disk[name], f"Only {name}", tmp_path / "repos" / f"only-{name}")

        payload = client.get("/api/profiles/projects/tree").json()

        labels = {project["label"] for project in payload["projects"] if not project["isNoProject"]}

        assert labels == {"Only default", "Only worker"}

    def test_a_named_profile_reads_only_its_own_tree(self, client, profiles_on_disk, tmp_path):
        # The per-profile read a native grant makes; its caller merges the profiles by mergeKey.
        for name in profiles_on_disk:
            (tmp_path / "repos" / f"only-{name}").mkdir(parents=True)
            _seed_session(profiles_on_disk[name], f"{name}-chat", source="cli")
            _seed_project(profiles_on_disk[name], f"Only {name}", tmp_path / "repos" / f"only-{name}")

        payload = client.get("/api/profiles/projects/tree", params={"profile": "worker"}).json()

        assert payload["errors"] == []
        assert {project["label"] for project in payload["projects"] if not project["isNoProject"]} == {"Only worker"}
        assert all(project["mergeKey"] for project in payload["projects"])
        sessions = [s for project in payload["projects"] for s in project.get("previewSessions") or []]
        assert {s["profile"] for s in sessions} == {"worker"}

    def test_a_profile_that_cannot_be_read_does_not_sink_the_rest(
        self, client, profiles_on_disk, tmp_path, monkeypatch
    ):
        (tmp_path / "repos" / "healthy").mkdir(parents=True)
        # A state.db has to exist for a profile to be visited at all.
        for name, home in profiles_on_disk.items():
            _seed_session(home, f"{name}-chat", source="cli")
        _seed_project(profiles_on_disk["default"], "Healthy", tmp_path / "repos" / "healthy")

        from tui_gateway import server as gateway_server

        real_build = gateway_server._build_project_tree

        def explode_for_worker(db, **kwargs):
            from hermes_constants import get_hermes_home

            if get_hermes_home().name == "worker":
                raise RuntimeError("worker store is unreadable")

            return real_build(db, **kwargs)

        monkeypatch.setattr(gateway_server, "_build_project_tree", explode_for_worker)

        payload = client.get("/api/profiles/projects/tree").json()

        assert [error["profile"] for error in payload["errors"]] == ["worker"]
        # The healthy profile's tree still lands; only the broken one drops out.
        assert "Healthy" in [project["label"] for project in payload["projects"]]
        assert [project["sessionCount"] for project in payload["projects"] if project["isNoProject"]] == [1]


class TestSidebarTruncation:

    def test_pinned_rows_inside_the_window_still_report_more_on_disk(self, client, profiles_on_disk):
        # Regression for #81484: the window is a LIMIT page by recency, so a
        # pin among the newest rows takes a slot. Discounting pins reported 18
        # < 20 and the sidebar never offered "Load more" for the older rows.
        home = profiles_on_disk["default"]
        params = {"recents_profile": "default", "recents_limit": 4}

        def window():
            payload = client.get("/api/profiles/sessions/sidebar", params=params).json()
            return len(payload["recents"]["sessions"]), payload["recents"]["profiles_truncated"]

        for index in range(3):
            _seed_session(home, f"s-{index}", source="desktop", pinned=index == 2)
        # Short list: the pin is already on the page, nothing to back-fill, no "more".
        assert window() == (3, {"default": False})

        for index in range(3, 6):
            _seed_session(home, f"s-{index}", source="desktop", pinned=index == 5)
        # Six on disk, two pins among the newest four: a full window, more below it.
        assert window() == (4, {"default": True})


class TestSidebarShowSubagents:
    """``sessions.show_subagents`` is read from each profile's OWN config and only widens recents (#97202)."""

    @staticmethod
    def _seed_subagent(home, parent_id, child_id):
        from hermes_state import SessionDB

        _seed_session(home, parent_id, source="desktop")
        db = SessionDB(db_path=home / "state.db")
        try:
            db.create_session(child_id, source="subagent", parent_session_id=parent_id,
                              model_config={"_delegate_from": parent_id})
            db.append_message(session_id=child_id, role="user", content="audit billing")
        finally:
            db.close()

    def test_recents_list_subagent_runs_only_for_the_profile_that_opted_in(self, client, profiles_on_disk):
        (profiles_on_disk["worker"] / "config.yaml").write_text("sessions:\n  show_subagents: true\n")
        self._seed_subagent(profiles_on_disk["default"], "default-parent", "default-sub")
        self._seed_subagent(profiles_on_disk["worker"], "worker-parent", "worker-sub")

        payload = client.get(
            "/api/profiles/sessions/sidebar",
            params={"recents_profile": "all", "recents_exclude": "cron,subagent", "messaging_exclude": "cli,cron,desktop"},
        ).json()

        assert payload["errors"] == []
        assert _slice_ids(payload, "recents") == {"default-parent", "worker-parent", "worker-sub"}
        # The messaging slice keeps its shape: a subagent run is not a platform thread.
        assert _slice_ids(payload, "messaging") == set()


class TestProjectTreeCli:
    """[daveey] ``hermes project tree``: each profile's own tree, unmerged, for the hub collector."""

    def _tree(self, capsys):
        import argparse
        import json

        from hermes_cli import projects_cmd

        parser = argparse.ArgumentParser()
        projects_cmd.build_parser(parser.add_subparsers(dest="command"))
        assert projects_cmd.projects_command(parser.parse_args(["project", "tree"])) == 0
        return {p["profile"]: p for p in json.loads(capsys.readouterr().out)["profiles"]}

    def test_each_profile_reports_its_own_nodes_without_merging(self, client, profiles_on_disk, tmp_path, capsys):
        shared = tmp_path / "repos" / "shared"
        shared.mkdir(parents=True)
        ids = {}
        for name, home in profiles_on_disk.items():
            _seed_session(home, f"{name}-chat", source="cli", cwd=shared)
            ids[name] = _seed_project(home, "Shared", shared)

        tree = self._tree(capsys)
        merged = client.get("/api/profiles/projects/tree").json()

        assert set(tree) == {"default", "worker"}
        for name in ("default", "worker"):
            assert tree[name]["ok"] is True
            node = next(n for n in tree[name]["nodes"] if n["id"].startswith("p_"))
            assert node["id"] == ids[name] and node["label"] == "Shared"
            assert node["sessionIds"] == [f"{name}-chat"] and node["previewIds"] == [f"{name}-chat"]
            assert "previewSessions" not in node
        # The route merges the same two per-profile nodes into one group.
        declared = [p for p in merged["projects"] if not p["isNoProject"]]
        assert len(declared) == 1 and declared[0]["sessionCount"] == 2

    def test_tree_is_read_only(self, profiles_on_disk, tmp_path, capsys):
        folder = tmp_path / "repo"
        folder.mkdir()
        home = profiles_on_disk["default"]
        _seed_session(home, "chat", source="cli", cwd=folder)
        _seed_project(home, "Repo", folder)
        before = {f: (home / f).read_bytes() for f in ("state.db", "projects.db")}
        self._tree(capsys)
        assert {f: (home / f).read_bytes() for f in before} == before

    def test_unreadable_profile_is_not_ok(self, profiles_on_disk, capsys):
        (profiles_on_disk["worker"] / "state.db").write_bytes(b"not a database" * 100)
        tree = self._tree(capsys)
        assert tree["worker"]["ok"] is False and tree["worker"]["nodes"] == []
        assert tree["default"]["ok"] is True


def test_sidebar_slices_share_one_kanban_read(client, profiles_on_disk, monkeypatch):
    """[daveey] The three slices stamp from one read of the kanban counts and waiting sources (a board write between
    slices made each one recompute everything), and stamp what an unscoped annotation of the same rows stamps."""
    from hermes_cli import kanban_session_activity as ksa

    home = profiles_on_disk["default"]
    _seed_session(home, "s_recent", source="cli")
    _seed_session(home, "s_cron", source="cron")
    _seed_session(home, "s_tg", source="telegram")
    calls = {"counts": 0, "extra": 0}
    real = ksa._all_counts

    def counts(**kw):
        calls["counts"] += 1
        with ksa._cache_lock:
            ksa._cache = None  # every unscoped call would recompute
        return real(**kw)

    def extra():
        calls["extra"] += 1
        return {sid: {f"t_{sid}"} for sid in ("s_recent", "s_cron", "s_tg")}

    monkeypatch.setattr(ksa, "_all_counts", counts)
    monkeypatch.setattr(ksa, "_extra_waiting", extra)
    payload = client.get("/api/profiles/sessions/sidebar").json()
    assert calls == {"counts": 1, "extra": 1}
    for name, sid in (("recents", "s_recent"), ("cron", "s_cron"), ("messaging", "s_tg")):
        row = next(r for r in payload[name]["sessions"] if r["id"] == sid)
        alone = ksa.annotate_kanban_activity([{"id": sid}])[0]
        assert row["kanban_waiting_on"] == alone["kanban_waiting_on"] == [f"t_{sid}"]
        assert row["kanban_active"] == alone["kanban_active"] == 1


def test_sidebar_and_projects_tree_exclude_synthetic_sources_without_config(client, profiles_on_disk):
    """Synthetic probe/test/scratch/tool/peer-mail/mr-preflight sources must stay out of
    sidebar recents, messaging, and projects tree even with empty default config."""
    home = profiles_on_disk["default"]
    for sid, source in (
        ("real-desktop", "desktop"),
        ("real-local", "local"),
        ("real-tg", "telegram"),
        ("real-cron", "cron"),
        ("syn-probe", "askeve-review-probe"),
        ("syn-test", "test"),
        ("syn-scratch", "scratch"),
        ("syn-tool", "tool"),
        ("syn-mail", "peer-mail"),
        ("syn-preflight", "mr-preflight"),
        ("syn-dispatch", "upkeep-dispatch"),
        ("syn-orphan-sub", "subagent"),
        ("syn-acp", "acp"),
        ("syn-custom-probe", "custom-probe"),
    ):
        _seed_session(home, sid, source=source)

    sidebar = client.get("/api/profiles/sessions/sidebar", params={"recents_profile": "default"}).json()
    assert sidebar["errors"] == []
    assert {r["id"]: r["automated"] for r in sidebar["recents"]["sessions"]} == {
        "real-desktop": False,
        "real-local": False,
    }
    assert {r["id"]: r["automated"] for r in sidebar["messaging"]["sessions"]} == {"real-tg": False}
    assert {r["id"]: r["automated"] for r in sidebar["cron"]["sessions"]} == {"real-cron": False}

    tree = client.get("/api/profiles/projects/tree", params={"preview_limit": 50}).json()
    assert tree["errors"] == []
    tree_ids = set(tree["scoped_session_ids"])
    assert {"real-desktop", "real-local"} <= tree_ids
    for synthetic_id in (
        "syn-probe", "syn-test", "syn-scratch", "syn-tool", "syn-mail",
        "syn-preflight", "syn-dispatch", "syn-orphan-sub", "syn-acp", "syn-custom-probe",
    ):
        assert synthetic_id not in tree_ids
