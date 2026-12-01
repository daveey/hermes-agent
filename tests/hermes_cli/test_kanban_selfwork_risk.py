"""Fail-closed contracts for self-work diff review selection."""

import difflib

import pytest

from hermes_cli.kanban_selfwork_risk import classify_diff, requires_full_check


def change(path="tests/hermes_cli/test_render.py", before="assert 1\n", after="assert 2\n", **extra):
    item = dict(old_path=path, new_path=path, status="M", binary=False,
                patch="".join(difflib.unified_diff(before.splitlines(True), after.splitlines(True),
                                                fromfile="a/" + path, tofile="b/" + path)))
    item.update(extra)
    return item


@pytest.mark.parametrize("path", [
    # Routine runtime / CLI bug fixes
    "hermes_cli/render.py",
    "hermes_cli/kanban_dispatch.py",
    "hermes_cli/context_switch_guard.py",
    "agent/tokenizer.py",
    "tools/file_search.py",
    "hermes_state_sessions.py",
    # UI tweaks
    "apps/desktop/src/App.tsx",
    "apps/desktop/src/components/TokenCounter.tsx",
    "web/src/components/Sidebar.tsx",
    "desktop-plugins/kanban/index.tsx",
    "ui-tui/src/panel.tsx",
    "apps/shared/src/format.ts",
    # Ordinary tests
    "tests/hermes_cli/test_render.py",
    "tests/hermes_cli/test_kanban_dispatch.py",
    "tests/cron/test_scheduler.py",
    "tests/conftest.py",
    "tests-js/desktop/sidebar.test.ts",
    # Docs
    "README.md",
    "docs/authors.md",
    "website/docs/getting-started.mdx",
])
def test_routine_bug_fixes_ui_tests_and_docs_are_automated(path):
    result = classify_diff([change(path)])
    assert result["risk"] == "automated"
    assert result["reasons"] and all(isinstance(reason, str) for reason in result["reasons"])
    assert requires_full_check([change(path)]) is False


@pytest.mark.parametrize("path", [
    "hermes_cli/auth_guard.py",
    "hermes_cli/oauth_flow.py",
    "hermes_cli/token_broker.py",
    "hermes_cli/vault_client.py",
    "agent/secret_scope.py",
    "tools/kms_signer.py",
    "hermes_cli/crypto_utils.py",
    "hermes_cli/signing.py",
    "agent/permissions.py",
    "hermes_cli/security_policy.py",
    "hermes_cli/bearer_token.py",
    "tests/test_credentials.py",
    "tests/test_auth.py",
    "tests/test_secrets.py",
    "tests/test_oauth.py",
    "tests/test_token_broker.py",
    "tests/test_api_key.py",
])
def test_security_and_auth_boundary_is_full(path):
    result = classify_diff([change(path)])
    assert result["risk"] == "full"
    assert requires_full_check([change(path)]) is True


@pytest.mark.parametrize("path", [
    "hermes_cli/quota_guard.py",
    "hermes_cli/money_guard.py",
    "hermes_cli/billing.py",
    "hermes_cli/budget_guard.py",
    "hermes_cli/pricing_table.py",
    "hermes_cli/payment_flow.py",
    "hermes_cli/spend_tracker.py",
    "tools/compute_rentals.py",
    "tests/test_quota.py",
    "tests/test_budget.py",
    "tests/test_billing.py",
    "tests/test_money.py",
    "tests/test_cost.py",
])
def test_money_spend_and_quota_boundary_is_full(path):
    result = classify_diff([change(path)])
    assert result["risk"] == "full"
    assert requires_full_check([change(path)]) is True


@pytest.mark.parametrize("path", [
    "sql/001_init.sql",
    "migrations/2026_add_sessions.py",
    "alembic/versions/001_initial.py",
    "hermes_state_schema.py",
    "hermes_cli/aurora_schema.py",
    "hermes_cli/persistence_schema.py",
    "hermes_cli/db_migration.py",
    "scripts/aurora_cutover.py",
    "db/query.sql",
])
def test_db_schema_migration_and_cutover_paths_are_full(path):
    result = classify_diff([change(path)])
    assert result["risk"] == "full"
    assert requires_full_check([change(path)]) is True


@pytest.mark.parametrize("before,after", [
    ("conn.execute('SELECT 1')\n", "conn.execute('ALTER TABLE sessions ADD COLUMN note TEXT')\n"),
    ("conn.execute('SELECT 1')\n", "conn.execute('CREATE TABLE foo (id INTEGER PRIMARY KEY)')\n"),
    ("conn.execute('SELECT 1')\n", "conn.execute('CREATE UNIQUE INDEX idx_foo ON sessions(id)')\n"),
    ("conn.execute('DROP TABLE old_cache')\n", "conn.execute('SELECT 1')\n"),
    ("SCHEMA_VERSION = 12\n", "SCHEMA_VERSION = 13\n"),
])
def test_hermes_state_sql_ddl_edits_are_full(before, after):
    item = change("hermes_state_sessions.py", before=before, after=after)
    assert classify_diff([item])["risk"] == "full"
    assert requires_full_check([item]) is True


def test_hermes_state_non_ddl_bug_fix_near_ddl_context_is_automated():
    before = "CREATE_SQL = 'CREATE TABLE sessions (id TEXT)'\nlimit = 10\nreturn rows[:limit]\n"
    after = "CREATE_SQL = 'CREATE TABLE sessions (id TEXT)'\nlimit = 25\nreturn rows[:limit]\n"
    item = change("hermes_state_sessions.py", before=before, after=after)
    assert classify_diff([item])["risk"] == "automated"
    assert requires_full_check([item]) is False


@pytest.mark.parametrize("path", [
    ".github/workflows/tests.yml",
    ".github/workflows/upstream-sync.yml",
    ".github/actions/setup/action.yml",
    "scripts/ci/upstream_sync.py",
    "hosts/hermes-hub/setup.sh",
    "deploy/rollout.py",
    "infra/ec2.tf",
    "terraform/main.tf",
    "docker/Dockerfile",
    "Dockerfile",
    "docker-compose.yml",
    "systemd/hermes-gateway.service",
    "launchd/com.hermes.gateway.plist",
    "scripts/hermes-sync",
    "hermes_cli/update_cmd.py",
    "hermes_cli/update_stage.py",
    "tests/hermes_cli/test_update_cmd.py",
])
def test_live_deploy_infra_ci_and_updater_boundary_is_full(path):
    result = classify_diff([change(path)])
    assert result["risk"] == "full"
    assert requires_full_check([change(path)]) is True


@pytest.mark.parametrize("path", [
    "hermes_cli/kanban_selfwork_risk.py",
    "tests/hermes_cli/test_kanban_selfwork_risk.py",
    "hermes_cli/kanban_selfwork_sampling.py",
    "home/bin/ship-only-guard",
    "scripts/push-guard",
    "scripts/live_checkout_guard_hook.py",
    "tests/scripts/test_live_checkout_guard_hook.py",
    "home/bin/hermes-core-wt-land",
    "lefthook.yml",
])
def test_review_merge_policy_and_checkout_guards_are_full(path):
    result = classify_diff([change(path)])
    assert result["risk"] == "full"
    assert requires_full_check([change(path)]) is True


@pytest.mark.parametrize("changes", [None, {}, "tests", [], [None], [{}]])
def test_invalid_collection_or_item_is_full(changes):
    assert classify_diff(changes)["risk"] == "full"


@pytest.mark.parametrize("extra", [
    {"patch": None}, {"patch": ""}, {"patch": 1}, {"patch": "garbage"},
    {"binary": True}, {"binary": None}, {"binary": 0},
    {"status": "T"}, {"status": "?"}, {"status": "R100"},
    {"old_path": "../tests/test_a.py"}, {"new_path": "/tests/test_a.py"},
    {"new_path": "tests/./test_a.py"}, {"new_path": "tests\\test_a.py"},
    {"new_path": "tests/test_a.py\n"}, {"new_path": None},
])
def test_malformed_or_uncertain_metadata_is_full(extra):
    assert classify_diff([change(**extra)])["risk"] == "full"


@pytest.mark.parametrize("field", ["old_path", "new_path", "status", "patch", "binary"])
def test_missing_required_field_is_full(field):
    item = change()
    del item[field]
    assert classify_diff([item])["risk"] == "full"


@pytest.mark.parametrize("patch", [
    "@@ -1 +1 @@\n-assert 1\n+assert 2\n",  # headerless Git patch is accepted
])
def test_valid_headerless_patch_is_supported(patch):
    assert classify_diff([change(patch=patch)])["risk"] == "automated"


@pytest.mark.parametrize("suffix", [
    "\nGIT binary patch\nliteral 2\n", "\nnew mode 100755\n",
    "\nnew file mode 120000\n", "\n... truncated ...\n", "\n+extra\n",
])
def test_unsafe_or_truncated_patch_is_full(suffix):
    assert classify_diff([change(patch=change()["patch"] + suffix)])["risk"] == "full"


def test_mismatched_hunk_counts_or_header_paths_are_full():
    patch = change()["patch"]
    assert classify_diff([change(patch=patch.replace("@@ -1 +1 @@", "@@ -1,9 +1 @@"))])["risk"] == "full"
    assert classify_diff([change(patch=patch.replace("a/tests/", "a/other/"))])["risk"] == "full"


def test_all_paths_must_qualify_without_mutating_inputs():
    items = [change("apps/desktop/src/App.tsx"), change("hermes_cli/auth_guard.py")]
    original = [dict(item) for item in items]
    assert classify_diff(items)["risk"] == "full"
    assert items == original
    assert classify_diff(tuple([
        change("hermes_cli/render.py"),
        change("apps/desktop/src/App.tsx"),
        change("tests/test_output.py"),
        change("README.md"),
    ]))["risk"] == "automated"


@pytest.mark.parametrize("old,new", [
    ("tests/test_render.py", "tests/test_print.py"),
    ("tests/test_auth.py", "tests/test_print.py"),
    ("tests/test_render.py", "hermes_cli/render.py"),
])
def test_renames_are_conservatively_full(old, new):
    assert classify_diff([change(old, new_path=new, status="R")])["risk"] == "full"


def test_diagnostics_do_not_echo_patch_contents():
    result = classify_diff([change(patch="secret-value-that-must-not-leak")])
    assert result["risk"] == "full"
    assert "secret-value" not in str(result)


@pytest.mark.parametrize("path", [
    "hermes_cli/auth_guard.py",
    "hermes_cli/quota_guard.py",
    "hermes_cli/money_guard.py",
    "hermes_cli/kanban_selfwork_risk.py",
    "scripts/live_checkout_guard_hook.py",
])
def test_comment_only_edits_never_bypass_high_risk_boundaries(path):
    assert classify_diff([change(path, "# Old wording.\n", "# New wording.\n")])["risk"] == "full"


@pytest.mark.parametrize("patch", [
    "@@ -0 +0 @@\n-assert 1\n+assert 2\n",
    "@@ -1 +1 @@\n-assert 1\n+assert 2",  # unmarked incomplete last line
    "@@ -1 +1 @@\n-assert 1\n+assert 2\n@@ -1 +1 @@\n-assert 1\n+assert 2\n",
])
def test_invalid_patch_coordinates_or_unmarked_truncation_are_full(patch):
    assert classify_diff([change(patch=patch)])["risk"] == "full"


@pytest.mark.parametrize("before,after,status,absent", [
    ("", "assert True\n", "A", "old_path"),
    ("assert True\n", "", "D", "new_path"),
])
def test_regular_routine_additions_and_deletions(before, after, status, absent):
    item = change(before=before, after=after, status=status, **{absent: None})
    assert classify_diff([item])["risk"] == "automated"


def test_git_regular_file_metadata_is_accepted_but_symlink_and_executable_are_full():
    item = change()
    preamble = "diff --git a/tests/hermes_cli/test_render.py b/tests/hermes_cli/test_render.py\n"
    assert classify_diff([change(patch=preamble + "index abcd..ef01 100644\n" + item["patch"])])["risk"] == "automated"
    for mode in ("120000", "100755", "160000"):
        assert classify_diff([change(patch=preamble + f"index abcd..ef01 {mode}\n" + item["patch"])])["risk"] == "full"


def test_title_metadata_cannot_reduce_risk():
    assert classify_diff([change("tests/test_auth.py", title="test-only wording")])["risk"] == "full"
