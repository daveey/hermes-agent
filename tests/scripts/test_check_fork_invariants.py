"""Contract tests for scripts/check_fork_invariants.py."""

from __future__ import annotations

from pathlib import Path
import shutil

from scripts import check_fork_invariants as cfi


def _seed_minimal_passing_repo(root: Path) -> None:
    """Create the smallest synthetic tree that satisfies every fork-invariant check."""
    for rel in cfi.REQUIRED_FILES:
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("// stub\n", encoding="utf-8")
    for rule in cfi.CONTENT_INVARIANTS:
        path = root / rule.rel_path
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("\n".join(rule.required) + "\n", encoding="utf-8")


def test_real_checkout_passes_fork_invariants() -> None:
    assert cfi.check_repo(cfi.ROOT) == []
    assert cfi.main(["--root", str(cfi.ROOT)]) == 0


def test_missing_test_file_fails(tmp_path: Path) -> None:
    _seed_minimal_passing_repo(tmp_path)
    (tmp_path / "tests/tui_gateway/test_startup_resume.py").unlink()
    failures = cfi.check_repo(tmp_path)
    assert any("tests/tui_gateway/test_startup_resume.py" in f for f in failures)


def test_reverted_content_invariant_and_forbidden_shimmer_fail(tmp_path: Path) -> None:
    _seed_minimal_passing_repo(tmp_path)
    layout = tmp_path / "apps/desktop/src/store/layout.ts"
    layout.write_text("export const $sidebarShowAllSessions = persistentAtom('x', false, Codecs.bool)\n",
                      encoding="utf-8")
    row = tmp_path / "apps/desktop/src/app/chat/sidebar/session-row.tsx"
    row.write_text("{showsRunningArc(dotState) && <span className=\"arc-border arc-row\" />}\n",
                   encoding="utf-8")

    failures = cfi.check_repo(tmp_path)
    assert any("layout.ts" in f for f in failures)
    assert any("session-row.tsx" in f and "forbidden" in f for f in failures)


def test_suppression_marker_allows_intentional_relocation(tmp_path: Path) -> None:
    _seed_minimal_passing_repo(tmp_path)
    layout = tmp_path / "apps/desktop/src/store/layout.ts"
    layout.write_text("// fork-invariant: ok — moved into sidebar-prefs module\n", encoding="utf-8")
    failures = cfi.check_repo(tmp_path)
    assert not any("layout.ts" in f for f in failures)


def test_deleted_content_invariant_file_fails(tmp_path: Path) -> None:
    _seed_minimal_passing_repo(tmp_path)
    (tmp_path / "gateway/session_mutations.py").unlink()
    failures = cfi.check_repo(tmp_path)
    assert any("gateway/session_mutations.py" in f for f in failures)
    shutil.rmtree(tmp_path, ignore_errors=True)
