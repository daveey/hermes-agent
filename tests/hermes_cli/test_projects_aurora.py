"""Aurora selection must not silently open the legacy projects store."""
import http.server
import json
import sqlite3
import threading

from tests._fixtures.projects_store import SCHEMA_SQL as PROJECT_SCHEMA_SQL
import pytest
from persistence.core.errors import StoreUnavailable, PermanentStoreError

from hermes_cli import projects_db
from hermes_constants import reset_hermes_home_override, set_hermes_home_override


@pytest.fixture
def home(tmp_path, monkeypatch):
    root = tmp_path / "hermes"
    root.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(root))
    monkeypatch.setenv("HERMES_AURORA_CP_URL", "http://127.0.0.1:1")
    monkeypatch.setenv("HERMES_AURORA_CP_TOKEN", "fixture-only")
    monkeypatch.delenv("HERMES_AURORA_PRIMARY", raising=False)
    return root


def test_primary_projects_fail_closed_without_touching_sqlite(home, monkeypatch):
    monkeypatch.setenv("HERMES_AURORA_PRIMARY", "1")
    with pytest.raises(StoreUnavailable):
        with projects_db.connect_closing() as conn:
            projects_db.list_projects(conn)
    assert not (home / "projects.db").exists()


def test_file_only_primary_and_profile_bound_home(home, monkeypatch):
    (home / "aurora-cp.env").write_text("HERMES_AURORA_PRIMARY=1\nHERMES_AURORA_CP_URL=http://127.0.0.1:1\nHERMES_AURORA_CP_TOKEN=fixture-only\n")
    profile = home / "profiles" / "reviewer"
    profile.mkdir(parents=True)
    token = set_hermes_home_override(profile)
    try:
        with projects_db.connect_closing() as conn:
            assert conn.profile == "reviewer"
            with pytest.raises(StoreUnavailable):
                projects_db.list_projects(conn)
        assert not (profile / "projects.db").exists()
    finally:
        reset_hermes_home_override(token)


def test_explicit_disposable_database_refuses_retired_storage(home, tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_AURORA_PRIMARY", "1")
    path = tmp_path / "fixture.db"
    with pytest.raises(StoreUnavailable, match="retired"):
        projects_db.connect(path)
    assert not path.exists()


def test_explicit_projects_false_refuses_retired_storage(home, monkeypatch):
    (home / "aurora-cp.env").write_text("HERMES_AURORA_PRIMARY=1\n")
    monkeypatch.setenv("HERMES_AURORA_PROJECTS", "0")
    with pytest.raises(StoreUnavailable, match="retired"):
        projects_db.connect()
    assert not (home / "projects.db").exists()


def test_missing_primary_token_never_opens_sqlite(home, monkeypatch):
    monkeypatch.setenv("HERMES_AURORA_PRIMARY", "1")
    for key in ("HERMES_AURORA_CP_TOKEN", "HERMES_CP_API_TOKEN", "HERMES_CONTROL_PLANE_TOKEN"):
        monkeypatch.delenv(key, raising=False)
    with pytest.raises(StoreUnavailable, match="requires a control-plane token"):
        projects_db.connect()
    assert not (home / "projects.db").exists()


def test_process_alias_overrides_file_and_explicit_live_path(home, monkeypatch):
    (home / "aurora-cp.env").write_text("HERMES_AURORA_PRIMARY=1\nHERMES_AURORA_CP_TOKEN=file-token\nHERMES_AURORA_CP_URL=http://127.0.0.1:2\n")
    monkeypatch.delenv("HERMES_AURORA_CP_TOKEN")
    monkeypatch.setenv("HERMES_CP_API_TOKEN", "process-token")
    with projects_db.connect_closing(home / "projects.db") as conn:
        assert conn.profile == "default"
        assert conn.token == "process-token"
        assert conn.url == "http://127.0.0.1:1"
    assert not (home / "projects.db").exists()


def test_dotenv_primary_routes_to_cp(home):
    (home / ".env").write_text("HERMES_AURORA_PRIMARY=1\n")
    with pytest.raises(StoreUnavailable):
        with projects_db.connect_closing() as conn:
            projects_db.list_projects(conn)
    assert not (home / "projects.db").exists()


@pytest.fixture
def cp_server():
    """Real localhost HTTP wire, with a disposable SQLite semantic oracle."""
    stores = {}
    transactions = set()

    class Handler(http.server.BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_POST(self):
            assert self.headers["Authorization"] == "Bearer fixture-only"
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            profile = body["profile"]
            if profile not in stores:
                stores[profile] = sqlite3.connect(":memory:", check_same_thread=False, isolation_level=None)
                stores[profile].executescript(PROJECT_SCHEMA_SQL)
                stores[profile].execute("PRAGMA foreign_keys=ON")
            conn = stores[profile]
            status = 200
            if self.path.endswith("/begin"):
                conn.execute("BEGIN IMMEDIATE")
                transactions.add(profile)
                result = {"tx_id": profile}
            elif self.path.endswith(("/commit", "/rollback")):
                conn.execute("COMMIT" if self.path.endswith("/commit") else "ROLLBACK")
                transactions.remove(profile)
                result = {"ok": True}
            else:
                results = []
                try:
                    for statement in body.get("statements", [body]):
                        sql = statement["sql"]
                        cur = conn.executemany(sql, statement["params_list"]) if "params_list" in statement else conn.execute(sql, statement.get("params", []))
                        results.append({"columns": [c[0] for c in cur.description or []], "rows": cur.fetchall(), "rowcount": cur.rowcount})
                    if profile not in transactions:
                        conn.commit()
                    result = {"results": results} if "statements" in body else results[0]
                except sqlite3.IntegrityError as exc:
                    result, status = {"detail": str(exc)}, 409
            self.send_response(status)
            self.end_headers()
            self.wfile.write(json.dumps(result).encode())

    server = http.server.HTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}"
    finally:
        server.shutdown()
        thread.join(timeout=5)
        server.server_close()
        for conn in stores.values():
            conn.close()


def test_http_projects_crud_transactions_and_close(home, monkeypatch, cp_server):
    monkeypatch.setenv("HERMES_AURORA_PRIMARY", "1")
    monkeypatch.setenv("HERMES_AURORA_CP_URL", cp_server)
    with projects_db.connect_closing() as conn:
        pid = projects_db.create_project(conn, name="HTTP", folders=[str(home / "repo")])
        assert projects_db.get_project(conn, pid).folders[0].is_primary
        projects_db.add_folder(conn, pid, str(home / "other"), is_primary=True)
        projects_db.set_active(conn, pid)
        assert projects_db.get_active_id(conn) == pid
        projects_db.record_discovered_repos(conn, [(str(home / "repo"), "repo")])
        assert projects_db.list_discovered_repos(conn)[0]["label"] == "repo"
        conn.execute("BEGIN IMMEDIATE")
        conn.execute("UPDATE projects SET name=? WHERE id=?", ["rollback", pid])
        conn.rollback()
        assert projects_db.get_project(conn, pid).name == "HTTP"
        with pytest.raises(PermanentStoreError):
            conn.execute("INSERT INTO projects (id,slug,name,created_at) VALUES (?,?,?,?)", [pid, "dup", "dup", 1])
        assert projects_db.archive_project(conn, pid)
        assert projects_db.list_projects(conn) == []
        assert projects_db.restore_project(conn, pid)
        assert projects_db.delete_project(conn, pid)
        assert conn.execute("SELECT * FROM project_folders").fetchall() == []
    with pytest.raises(PermanentStoreError):
        conn.execute("SELECT * FROM projects")
    assert not (home / "projects.db").exists()