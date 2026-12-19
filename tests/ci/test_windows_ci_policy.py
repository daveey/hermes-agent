"""Windows is no longer built, tested or shipped by CI on any trigger."""
from pathlib import Path

import pytest
from ruamel.yaml import YAML

from tests.ci import _gha_expr as gha

ROOT = Path(__file__).resolve().parents[2] / ".github/workflows"
DIAGNOSTICS = (
    "windows-bundle-sdk.yml", "windows-venv-e2e.yml",
    "windows-install-update-e2e.yml", "windows-desktop-attach-e2e.yml",
)


def load(name):
    return YAML(typ="safe").load((ROOT / name).read_text(encoding="utf-8-sig"))


def disabled(job):
    return str(job.get("if", "")).strip() in ("${{ false }}", "false", "False")


def windows(value):
    return "windows" in str(value).lower()


def runner_cells(job, event):
    matrix = job.get("strategy", {}).get("matrix", {})
    if isinstance(matrix, dict) and isinstance(matrix.get("target"), str):
        matrix = {**matrix, "target": gha.render(matrix["target"], {"github": {"event_name": event}})}
    return job.get("runs-on", ""), matrix


@pytest.mark.parametrize("event", ["pull_request", "push", "merge_group"])
def test_automatic_workflow_call_graph_has_no_windows_runner(event):
    def visit(name, stack):
        assert name not in stack, f"recursive workflow call: {stack} -> {name}"
        for key, job in load(name).get("jobs", {}).items():
            if disabled(job):
                continue
            assert not windows(runner_cells(job, event)), f"{event}: {name}/{key} allocates Windows"
            uses = job.get("uses", "")
            if uses.startswith("./.github/workflows/"):
                visit(uses.rsplit("/", 1)[1], (*stack, name))

    for path in ROOT.glob("*.y*ml"):
        if event in load(path.name).get("on", {}):
            visit(path.name, ())


@pytest.mark.parametrize("name", DIAGNOSTICS)
def test_retired_windows_diagnostics_are_dispatch_only_and_inert(name):
    workflow = load(name)
    assert set(workflow["on"]) == {"workflow_dispatch"}
    assert workflow["jobs"] and all(disabled(job) for job in workflow["jobs"].values())


def test_no_enabled_workflow_job_allocates_windows_on_any_trigger():
    for path in ROOT.glob("*.y*ml"):
        for key, job in load(path.name).get("jobs", {}).items():
            if disabled(job):
                continue
            assert not windows(runner_cells(job, "workflow_dispatch")), (path.name, key)


def test_release_plans_require_only_shipped_platforms():
    from scripts.releases import job_groups, lanes, stable
    from scripts.releases.desktop_targets import NATIVE_LEGS, TARGETS

    for policy in lanes.POLICIES:
        selected = lanes.select(policy=policy)
        assert not selected & {"windows", "windows-store", "windows-live"}
        assert not any("win32" in name or "windows" in name
                       for name, enabled in lanes.jobs_to_run(selected, policy).items() if enabled)
        assert lanes.targets(selected) <= {"macos/arm64", "termux/aarch64"}
        assert lanes.handoffs(selected, stable.CANDIDATE_HANDOFFS)
    assert TARGETS == (("darwin", "arm64"),)
    assert NATIVE_LEGS == ("darwin-arm64",)
    assert not any("win32" in name for name in job_groups.parse_jobs(None))


@pytest.mark.parametrize("policy", ["stable", "canary", "commit"])
@pytest.mark.parametrize("lane", ["windows", "windows-store", "windows-live"])
@pytest.mark.parametrize("option", ["only", "with_"])
def test_new_claims_refuse_retired_windows_lanes(policy, lane, option):
    from scripts.releases import lanes

    with pytest.raises(ValueError, match="retired|cannot run"):
        lanes.select(policy=policy, **{option: [lane]})


def test_old_store_claims_cannot_submit_even_with_credentials(monkeypatch):
    from scripts.releases import sequencer, store

    def forbidden(*_args):
        pytest.fail("retired Store publication performed external work")

    monkeypatch.setattr(store, "release_from_env", forbidden)
    record = {"state": "published", "lanes": {"windows-store"}, "version": "1.2.3"}
    sequencer._reconcile_store({"MS_STORE_PRODUCT_ID": "inert-fixture"}, [record], forbidden)
    for name in ("stable-release.yml", "stable-release-publication.yml"):
        for job in load(name)["jobs"].values():
            for step in job.get("steps", []):
                assert not any(key.startswith("MS_STORE_") for key in step.get("env", {}))


def test_commit_page_expects_no_retired_windows_receipt():
    from tests.scripts.test_render_builds_publication import rbt

    assert not any(name.startswith(("win32", "windows")) for name in rbt.COMMIT_RECEIPT_NAMES)
    summary = rbt.render_commit_summary([], "https://example.invalid", "a" * 40, {})
    assert "Windows" not in summary
    assert "macOS Apple Silicon" in summary


def test_macos_tests_remain_native_and_required():
    jobs = load("tests-os.yml")["jobs"]
    assert set(jobs) == {"os-tests"}
    job = jobs["os-tests"]
    assert "macos" in job["runs-on"]
    assert any("list_os_marked_tests.py" in step.get("run", "") and '"macos"' in step["run"]
               for step in job["steps"])
    assert all("HERMES_TEST_SLICE" not in step.get("env", {}) for step in job["steps"])
    assert "tests-os" in load("ci.yaml")["jobs"]["all-checks-pass"]["needs"]