"""Execute the CI installer with disposable apt sources and an inert apt binary."""

import json
import os
from pathlib import Path
import subprocess
import sys

import pytest
from ruamel.yaml import YAML


ROOT = Path(__file__).resolve().parents[3]
SCRIPT = ROOT / "scripts/ci/install_tauri_deps.sh"
pytestmark = pytest.mark.platforms("linux")


@pytest.fixture
def installer(tmp_path, monkeypatch):
    sources = tmp_path / "apt"
    parts = sources / "sources.list.d"
    parts.mkdir(parents=True)
    legacy = (
        "deb [signed-by=/usr/share/keyrings/ubuntu-archive-keyring.gpg] "
        "http://us-east-1.ec2.archive.ubuntu.com/ubuntu/ noble main universe\n"
    )
    deb822 = (
        "Types: deb\nURIs: http://azure.archive.ubuntu.com/ubuntu/ "
        "http://us-west-2.ec2.archive.ubuntu.com/ubuntu/\n"
        "Suites: noble noble-updates noble-backports\n"
        "Components: main restricted universe multiverse\n"
        "Signed-By: /usr/share/keyrings/ubuntu-archive-keyring.gpg\n\n"
        "Types: deb\nURIs: http://security.ubuntu.com/ubuntu/\n"
        "Suites: noble-security\nComponents: main\n"
        "Signed-By: /usr/share/keyrings/ubuntu-archive-keyring.gpg\n"
    )
    (sources / "sources.list").write_text(legacy)
    (parts / "ubuntu.sources").write_text(deb822)
    third_party = "deb https://packages.example.com/ubuntu noble main\n"
    (parts / "vendor.list").write_text(third_party)
    (parts / "ignored.save").write_text("not an active apt source\n")
    bins = tmp_path / "bin"
    bins.mkdir()
    log = tmp_path / "calls.jsonl"
    sudo = bins / "sudo"
    sudo.write_text(
        f"#!{sys.executable}\n"
        "import json, os, sys\n"
        "with open(os.environ['INSTALL_LOG'], 'a') as f:\n"
        "    f.write(json.dumps({'sudo': sys.argv[1:]}) + '\\n')\n"
        "os.execvp(sys.argv[1], sys.argv[1:])\n"
    )
    apt = bins / "apt-get"
    apt.write_text(
        f"#!{sys.executable}\n"
        "import json, os, pathlib, sys\n"
        "options = dict(x.split('=', 1) for x in sys.argv[1:] if '=' in x)\n"
        "main = pathlib.Path(options['Dir::Etc::sourcelist'])\n"
        "parts = pathlib.Path(options['Dir::Etc::sourceparts'])\n"
        "row = {'args': sys.argv[1:], 'main': main.read_text(),\n"
        "       'parts': {p.name: p.read_text() for p in parts.iterdir()},\n"
        "       'temporary_root': str(main.parent)}\n"
        "with open(os.environ['INSTALL_LOG'], 'a') as f:\n"
        "    f.write(json.dumps(row) + '\\n')\n"
        "command = 'update' if 'update' in sys.argv else 'install'\n"
        "sys.exit(int(os.environ.get('FAIL_' + command.upper(), '0')))\n"
    )
    sudo.chmod(0o755)
    apt.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bins}:{os.environ['PATH']}")
    monkeypatch.setenv("INSTALL_LOG", str(log))
    monkeypatch.setenv("TMPDIR", str(tmp_path))

    def run(update=0, install=0, workflow=False):
        before = {p.relative_to(sources): p.read_bytes() for p in sources.rglob("*") if p.is_file()}
        monkeypatch.setenv("FAIL_UPDATE", str(update))
        monkeypatch.setenv("FAIL_INSTALL", str(install))
        command = ["bash", str(SCRIPT), str(sources)]
        if workflow:
            config = YAML(typ="safe").load((ROOT / ".github/workflows/rust-tests.yml").read_text())
            job = config["jobs"]["bootstrap-installer"]
            step = next(s for s in job["steps"] if s.get("name") == "Install Tauri system dependencies")
            assert step["timeout-minutes"] == 10
            assert job["timeout-minutes"] == 30
            cargo = next(s for s in job["steps"] if s.get("name") == "cargo test")
            assert cargo["run"] == "cargo test --lib"
            command = ["bash", "-e", "-c", step["run"] + ' "$1"', "bash", str(sources)]
        result = subprocess.run(
            command, cwd=ROOT, capture_output=True,
            text=True, encoding="utf-8", timeout=10, check=False,
        )
        rows = [json.loads(line) for line in log.read_text().splitlines()]
        after = {p.relative_to(sources): p.read_bytes() for p in sources.rglob("*") if p.is_file()}
        assert after == before
        for row in rows:
            if "temporary_root" in row:
                assert not Path(row["temporary_root"]).exists()
        return result, rows

    return run, sources, legacy, deb822, third_party


def test_routes_only_cloud_archives_and_installs_all_dependencies(installer):
    run, _, legacy, deb822, third_party = installer
    result, rows = run()
    assert result.returncode == 0, result.stderr
    calls = [r for r in rows if "args" in r]
    assert len(calls) == 2
    for call in calls:
        assert call["main"] == legacy.replace(
            "http://us-east-1.ec2.archive.ubuntu.com", "https://archive.ubuntu.com",
        )
        assert call["parts"] == {
            "ubuntu.sources": deb822.replace(
                "http://azure.archive.ubuntu.com", "https://archive.ubuntu.com",
            ).replace("http://us-west-2.ec2.archive.ubuntu.com", "https://archive.ubuntu.com"),
            "vendor.list": third_party,
        }
        assert "Acquire::Retries=2" in call["args"]
        assert "Acquire::http::Timeout=20" in call["args"]
        assert "Acquire::https::Timeout=20" in call["args"]
        assert "APT::Update::Error-Mode=any" in call["args"]
    assert calls[0]["args"][-1] == "update"
    assert calls[1]["args"][-9:] == [
        "install", "--no-install-recommends", "-y", "libwebkit2gtk-4.1-dev",
        "libappindicator3-dev", "librsvg2-dev", "libxdo-dev", "libssl-dev", "patchelf",
    ]
    assert [r["sudo"][:3] for r in rows if "sudo" in r] == [
        ["timeout", "--kill-after=10s", "120s"],
        ["timeout", "--kill-after=10s", "420s"],
    ]


@pytest.mark.parametrize(("update", "install", "count"), [(100, 0, 1), (0, 100, 2), (124, 0, 1)])
def test_acquisition_failure_is_not_success_or_unbounded_retry(installer, update, install, count):
    run, *_ = installer
    result, rows = run(update=update, install=install)
    assert result.returncode == (update or install)
    assert len([r for r in rows if "args" in r]) == count


@pytest.mark.parametrize("filename,template", [
    ("sources.list", "deb {uri} noble main universe\n"),
    ("sources.list.d/ubuntu.sources", "Types: deb\nURIs: {uri}\nSuites: noble noble-security\nComponents: main universe\nSigned-By: /usr/share/keyrings/ubuntu-archive-keyring.gpg\n"),
])
def test_blacksmith_mirror_indirection_routes_without_modifying_runner(installer, filename, template):
    run, sources, *_ = installer
    uri = "mirror+file:/etc/apt/blacksmith-ubuntu-mirrors.txt"
    original = template.format(uri=uri)
    (sources / filename).write_text(original)
    unrelated = (
        "deb mirror+file:/etc/apt/vendor-mirrors.txt noble main\n"
        "deb mirror+file:/etc/apt/blacksmith-ubuntu-mirrors.txt.backup noble main\n"
    )
    (sources / "sources.list.d/vendor.list").write_text(unrelated)
    result, rows = run(workflow=True)
    assert result.returncode == 0, result.stderr
    for call in [r for r in rows if "args" in r]:
        actual = call["main"] if filename == "sources.list" else call["parts"]["ubuntu.sources"]
        assert actual == template.format(uri="https://archive.ubuntu.com/ubuntu")
        assert call["parts"]["vendor.list"] == unrelated


def test_deb822_only_image_runs_actual_workflow_command(installer):
    run, sources, *_ = installer
    (sources / "sources.list").unlink()
    result, rows = run(workflow=True)
    assert result.returncode == 0, result.stderr
    assert [r["main"] for r in rows if "args" in r] == ["", ""]
