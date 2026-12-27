"""Path-selection tests for the live Forgejo integration CI gate.

These run in the ordinary qualification job on every PR, so a pattern
that drifts away from a file the live tests actually load is caught
before the Docker suite ever runs.
"""

from __future__ import annotations

import ast
import importlib.util
import subprocess
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPT = REPO_ROOT / ".github" / "scripts" / "forgejo_integration_paths.py"
spec = importlib.util.spec_from_file_location("forgejo_integration_paths", SCRIPT)
assert spec is not None
assert spec.loader is not None
paths = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = paths
spec.loader.exec_module(paths)

APPLICABLE = [
    "components/git-host/forgejo/deploy/tasks/forgejo-repository.yml",
    "components/git-host/forgejo/agent-access/reconcile.py",
    "tests/forgejo/test_delivery.py",
    "tests/forgejo/conftest.py",
    "tests/forgejo/runner.py",
    "tests/test_ansible_integration.py",
    "tests/profile_fixture.py",
    "tests/test_forgejo_agent_access.py",
    "tests/test_forgejo_agent_access_v2.py",
    "tests/conftest.py",
    "deploy/playbooks/deploy.yml",
    "deploy/playbooks/verify.yml",
    "deploy/roles/component/tasks/main.yml",
    "components/observability/grafana/deploy/templates/grafana.compose.yml.j2",
    "components/agent-runtime/hermes/deploy/tasks/hermes.yml",
    "config/catalog/components.yml",
    "config/catalog/forgejo-runner.yml",
    "qualification/ci/forgejo-runner.Dockerfile",
    "qualification/ci/native-delivery.fixture.yaml",
    "control_plane/clients/forgejo.py",
    "control_plane/clients/http.py",
    "control_plane/common/yaml_io.py",
    "control_plane/catalog/pins.py",
    "control_plane/delivery/merge.py",
    "control_plane/delivery/policy.py",
    "control_plane/sandbox/forge.py",
    "control_plane/sandbox/handoff.py",
    "control_plane/sandbox/services.py",
    "control_plane/sandbox/preflight.py",
    "ansible.cfg",
    "requirements.yml",
    "requirements.lock",
    "requirements-dev.txt",
    "mise.toml",
    "mise.lock",
    "components/knowledge/vault/role/shared_vault/tasks/main.yml",
    "components/chat/zulip/role/zulip_ingress/tasks/main.yml",
    ".github/workflows/qualification.yml",
    ".github/scripts/forgejo_integration_paths.py",
    "tests/test_forgejo_integration_paths.py",
]

NOT_APPLICABLE = [
    "README.md",
    "tests/test_delivery.py",
    "tests/test_pagination.py",
    "components/orchestration/paperclip/deploy/tasks/main.yml",
    "components/agent-runtime/hermes/image/Dockerfile",
    "components/observability/grafana/README.md",
    "docs/architecture.md",
    "qualification/ci/ubuntu-24.04.yaml",
]


@pytest.mark.parametrize("path", APPLICABLE)
def test_applicable_paths(path: str) -> None:
    assert paths.matches(path)
    assert paths.is_applicable([path])


@pytest.mark.parametrize("path", NOT_APPLICABLE)
def test_unrelated_paths_do_not_trigger_live_suite(path: str) -> None:
    assert not paths.matches(path)
    assert not paths.is_applicable([path])


def test_empty_change_set_is_not_applicable() -> None:
    assert not paths.is_applicable([])
    assert paths.matching_files([]) == []


def test_one_match_among_unrelated_files_is_applicable() -> None:
    files = ["README.md", "tests/forgejo/test_runner.py", "docs/architecture.md"]
    assert paths.matching_files(files) == ["tests/forgejo/test_runner.py"]
    assert paths.is_applicable(files)


def test_every_trigger_pattern_matches_a_real_file() -> None:
    all_files = [
        str(p.relative_to(REPO_ROOT))
        for p in REPO_ROOT.rglob("*")
        if p.is_file() and ".git/" not in str(p.relative_to(REPO_ROOT))
    ]
    for pattern in paths.TRIGGER_PATTERNS:
        hits = [f for f in all_files if paths.fnmatch.fnmatchcase(f, pattern)]
        assert hits, f"trigger pattern matches no file in the repo: {pattern}"


def _write_junit(tmp_path: Path, body: str) -> Path:
    report = tmp_path / "native-installation.xml"
    report.write_text(body, encoding="utf-8")
    return report


def test_check_junit_passes_with_tests_and_no_skips(tmp_path: Path) -> None:
    report = _write_junit(
        tmp_path,
        '<testsuites><testsuite tests="3" skipped="0">'
        '<testcase name="a"/><testcase name="b"/><testcase name="c"/>'
        "</testsuite></testsuites>",
    )
    assert paths.junit_counts(report) == (3, 0)
    assert paths.check_junit(report) == 0


def test_check_junit_fails_when_a_live_test_is_skipped(tmp_path: Path) -> None:
    report = _write_junit(
        tmp_path,
        '<testsuites><testsuite tests="2" skipped="1">'
        '<testcase name="a"/><testcase name="b"><skipped/></testcase>'
        "</testsuite></testsuites>",
    )
    assert paths.junit_counts(report) == (2, 1)
    assert paths.check_junit(report) == 1


def test_check_junit_fails_on_empty_or_missing_report(tmp_path: Path) -> None:
    empty = _write_junit(
        tmp_path,
        '<testsuites><testsuite tests="0" skipped="0"></testsuite></testsuites>',
    )
    assert paths.check_junit(empty) == 1
    assert paths.check_junit(tmp_path / "missing.xml") == 1


def test_detect_manual_dispatch_always_applicable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    output = tmp_path / "github_output"
    monkeypatch.setenv("GITHUB_OUTPUT", str(output))
    assert paths.detect("workflow_dispatch", "", "") == 0
    assert output.read_text() == "applicable=true\n"


def test_detect_pull_request_without_base_sha_fails_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    output = tmp_path / "github_output"
    monkeypatch.setenv("GITHUB_OUTPUT", str(output))
    assert paths.detect("pull_request", "", "abc") == 0
    assert output.read_text() == "applicable=true\n"


def _run_git(repo: Path, *args: str) -> str:
    result = subprocess.run(  # noqa: S603 -- git from PATH, argv form, no shell
        ["git", "-C", str(repo), *args],  # noqa: S607 -- git from PATH
        capture_output=True,
        text=True,
        check=True,
    )
    return result.stdout.strip()


def test_detect_pull_request_in_real_git_repo(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Real temporary git repo, no mocks: unrelated change vs. failing diff."""
    repo = tmp_path / "repo"
    repo.mkdir()
    _run_git(repo, "init", "-q")
    _run_git(repo, "config", "user.email", "test@example.invalid")
    _run_git(repo, "config", "user.name", "Test")
    (repo / "README.md").write_text("base\n", encoding="utf-8")
    _run_git(repo, "add", "README.md")
    _run_git(repo, "commit", "-q", "-m", "base")
    base = _run_git(repo, "rev-parse", "HEAD")
    (repo / "README.md").write_text("unrelated\n", encoding="utf-8")
    _run_git(repo, "add", "README.md")
    _run_git(repo, "commit", "-q", "-m", "unrelated change")
    head = _run_git(repo, "rev-parse", "HEAD")

    monkeypatch.chdir(repo)
    output = tmp_path / "github_output"
    monkeypatch.setenv("GITHUB_OUTPUT", str(output))
    assert paths.detect("pull_request", base, head) == 0
    assert output.read_text() == "applicable=false\n"

    # A git diff that fails (unknown base SHA) must fail closed.
    output.write_text("", encoding="utf-8")
    assert paths.detect("pull_request", "0" * 40, head) == 0
    assert output.read_text() == "applicable=true\n"


def _resolve_import(module: str, level: int, current: Path) -> Path | None:
    """Resolve a local import to a file under the repo root, or None."""
    if level:
        base = current.parent
        for _ in range(level - 1):
            base = base.parent
        candidate = base.joinpath(*(module.split(".") if module else []))
    else:
        candidate = REPO_ROOT.joinpath(*module.split("."))
    for path in (candidate.with_suffix(".py"), candidate / "__init__.py"):
        if path.is_file():
            return path
    return None


def _loaded_local_files(entry_points: list[Path]) -> set[str]:
    """Walk local imports transitively from *entry_points*."""
    seen: set[str] = set()
    stack = list(entry_points)
    while stack:
        current = stack.pop()
        relative = str(current.relative_to(REPO_ROOT))
        if relative in seen or not current.is_file():
            continue
        seen.add(relative)
        try:
            tree = ast.parse(current.read_text(encoding="utf-8"))
        except SyntaxError:
            continue
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                candidates = [name.name for name in node.names]
            elif isinstance(node, ast.ImportFrom):
                candidates = [node.module or ""]
                candidates += [
                    f"{node.module}.{name.name}" if node.module else name.name
                    for name in node.names
                ]
            else:
                continue
            for candidate in candidates:
                if candidate:
                    resolved = _resolve_import(
                        candidate, getattr(node, "level", 0), current
                    )
                    if resolved is not None:
                        stack.append(resolved)
    return seen


def test_every_file_loaded_by_the_live_tests_triggers_the_suite() -> None:
    """The import walk cannot drift away from TRIGGER_PATTERNS again.

    Entry points are the live suite itself plus the fixtures it imports
    (tests/forgejo/**, test_ansible_integration.py, profile_fixture.py,
    test_forgejo_agent_access*.py, tests/conftest.py).
    """
    entry_points = [
        *sorted((REPO_ROOT / "tests" / "forgejo").rglob("*.py")),
        REPO_ROOT / "tests" / "test_ansible_integration.py",
        REPO_ROOT / "tests" / "profile_fixture.py",
        REPO_ROOT / "tests" / "conftest.py",
        *sorted(REPO_ROOT.glob("tests/test_forgejo_agent_access*.py")),
    ]
    loaded = _loaded_local_files(entry_points)
    assert len(loaded) > 100, f"import walk found only {len(loaded)} files; check it"
    unmatched = sorted(path for path in loaded if not paths.matches(path))
    assert unmatched == [], (
        "live tests load files no trigger pattern covers: " + ", ".join(unmatched)
    )


def test_detect_push_without_shas_fails_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    output = tmp_path / "github_output"
    monkeypatch.setenv("GITHUB_OUTPUT", str(output))
    assert paths.detect("push", "", "") == 0
    assert output.read_text() == "applicable=true\n"


def test_changed_files_includes_both_paths_when_a_watched_file_is_renamed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def git(*args: str) -> str:
        res = subprocess.run(  # noqa: S603 -- fixed test argv, no shell
            ["git", *args],  # noqa: S607 -- git from PATH in test fixture
            cwd=tmp_path,
            capture_output=True,
            text=True,
            check=True,
        )
        return res.stdout.strip()

    git("init", "-b", "main")
    git("config", "user.name", "Test")
    git("config", "user.email", "test@example.invalid")
    src = tmp_path / "components" / "git-host" / "forgejo" / "sample.py"
    src.parent.mkdir(parents=True)
    src.write_text("VALUE = 1\n")
    git("add", ".")
    git("commit", "-m", "base")
    base = git("rev-parse", "HEAD")

    dst = tmp_path / "docs" / "sample.py"
    dst.parent.mkdir(parents=True)
    git("mv", str(src.relative_to(tmp_path)), str(dst.relative_to(tmp_path)))
    git("commit", "-m", "rename out of watched path")
    head = git("rev-parse", "HEAD")

    monkeypatch.chdir(tmp_path)
    files = paths.changed_files(base, head)
    assert "components/git-host/forgejo/sample.py" in files
    assert "docs/sample.py" in files
    assert paths.is_applicable(files)
