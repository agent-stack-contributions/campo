"""Verify the pylint and import-linter gates over control_plane/, components/, and skills/."""

import configparser
import importlib.util
import re
import shutil
import subprocess
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
PYLINT_ALLOWLIST = REPO_ROOT / "qualification" / "quality" / "pylint-allowlist.txt"
IMPORTLINTER_CONFIG = REPO_ROOT / ".importlinter"

#: ``control_plane/sandbox/cli.py:12:0: C0302: Too many lines in module (944/500) (too-many-lines)``
PYLINT_FINDING = re.compile(
    r"^(?P<path>[^:]+\.py):\d+:\d+: (?P<code>[A-Z]\d{4}): .*\((?P<symbol>[a-z][a-z0-9-]*)\)$"
)


def pylint_targets() -> list[str]:
    """Return ``control_plane``, ``skills``, and every component Python file."""
    components = sorted(
        str(path.relative_to(REPO_ROOT))
        for path in (REPO_ROOT / "components").rglob("*.py")
        if not any(part.startswith(".") or part == "__pycache__" for part in path.parts)
    )
    return ["control_plane", "skills", *components]


def allowlist() -> set[str]:
    """Allowed ``<path>:<message-id>`` pylint findings, e.g. ``x.py:C0302``."""
    lines = PYLINT_ALLOWLIST.read_text(encoding="utf-8").splitlines()
    return {
        line.strip()
        for line in lines
        if line.strip() and not line.lstrip().startswith("#")
    }


def pylint_findings() -> set[str]:
    """Every finding pylint reports for the target under the repo rcfile."""
    done = subprocess.run(  # noqa: S603 -- fixed lint command, never model input
        [
            sys.executable,
            "-m",
            "pylint",
            "--rcfile",
            "pyproject.toml",
            "--score=n",
            *pylint_targets(),
        ],
        capture_output=True,
        text=True,
        cwd=str(REPO_ROOT),
        timeout=600,
        check=False,
    )
    findings = set()
    for line in done.stdout.splitlines():
        match = PYLINT_FINDING.match(line)
        if match:
            findings.add(f"{match['path']}:{match['code']}")
    assert len(findings) > 0 or done.returncode == 0, done.stdout + done.stderr
    return findings


#: Runs the console script when only the library is importable.
LINT_IMPORTS_BOOTSTRAP = (
    "import sys; from importlinter.cli import lint_imports_command; "
    "sys.exit(lint_imports_command())"
)


def lint_imports_command(config: Path) -> list[str]:
    """A ``lint-imports`` invocation, however this interpreter ships it."""
    beside = Path(sys.executable).with_name("lint-imports")
    if beside.exists():
        return [str(beside), "--no-cache", str(config)]
    on_path = shutil.which("lint-imports")
    if on_path is not None:
        return [on_path, "--no-cache", str(config)]
    return [
        sys.executable,
        "-c",
        LINT_IMPORTS_BOOTSTRAP,
        "--no-cache",
        str(config),
    ]


def test_the_pylint_allowlist_only_shrinks():
    assert PYLINT_ALLOWLIST.is_file()
    text = PYLINT_ALLOWLIST.read_text(encoding="utf-8")
    assert "only shrinks" in text
    codes = {entry.rsplit(":", 1)[1] for entry in allowlist()}
    assert all(re.fullmatch(r"[A-Z]\d{4}", code) for code in codes), codes
    assert all(entry.count(":") == 1 for entry in allowlist())


def test_pylint_over_control_plane_matches_the_allowlist():
    """Keep every control_plane/, components/, and skills/ module free of new pylint debt."""
    assert importlib.util.find_spec("pylint") is not None, (
        "pylint is missing, so the gate is off: install requirements-dev.txt"
    )
    observed = pylint_findings()
    allowed = allowlist()
    unlisted = sorted(observed - allowed)
    assert not unlisted, (
        "pylint reports findings that are not in "
        f"{PYLINT_ALLOWLIST.relative_to(REPO_ROOT)}: {unlisted}"
    )
    stale = sorted(allowed - observed)
    assert not stale, (
        f"{PYLINT_ALLOWLIST.relative_to(REPO_ROOT)} lists findings that no longer fire: "
        f"{stale} — remove them"
    )


def test_the_import_contracts_cover_the_layering_rules():
    document = configparser.ConfigParser()
    document.read(IMPORTLINTER_CONFIG, encoding="utf-8")
    assert document["importlinter"]["root_package"] == "control_plane"
    contracts = [
        section
        for section in document.sections()
        if section.startswith("importlinter:contract")
    ]
    assert contracts, "no contracts declared"
    declared = {
        field
        for contract in contracts
        for field in document[contract].get("source_modules", "").split()
    }
    assert {"control_plane.delivery", "control_plane.git_access"} <= declared
    forbidden = {
        field
        for contract in contracts
        for field in document[contract].get("forbidden_modules", "").split()
    }
    assert "control_plane.sandbox" in forbidden


def test_lint_imports_keeps_every_contract():
    assert importlib.util.find_spec("importlinter") is not None, (
        "import-linter is missing, so the gate is off: install requirements-dev.txt"
    )
    done = subprocess.run(  # noqa: S603 -- fixed lint command, never model input
        lint_imports_command(IMPORTLINTER_CONFIG),
        capture_output=True,
        text=True,
        cwd=str(REPO_ROOT),
        timeout=600,
        check=False,
    )
    assert done.returncode == 0, done.stdout + done.stderr
    assert "broken" in done.stdout


def test_top_level_and_component_directories_have_non_empty_readme():
    """Every top-level folder (except LICENSES) and component provider needs a README."""
    git = shutil.which("git")
    assert git is not None
    tracked = subprocess.check_output(  # noqa: S603 -- fixed git ls-files
        [git, "ls-files"], cwd=str(REPO_ROOT), text=True
    ).splitlines()
    top_dirs = {
        parts[0]
        for rel in tracked
        if len(parts := rel.split("/")) > 1
        and not parts[0].startswith(".")
        and parts[0] != "LICENSES"
    }
    component_dirs = {
        "/".join(parts[:3]) if parts[1] != "build" else "components/build"
        for rel in tracked
        if (parts := rel.split("/"))[0] == "components"
        and (
            (len(parts) > 2 and parts[1] == "build")
            or (len(parts) > 3 and parts[1] != "build")
        )
    }
    missing = []
    for folder in sorted(top_dirs | component_dirs):
        readme = REPO_ROOT / folder / "README.md"
        if not readme.is_file() or not readme.read_text(encoding="utf-8").strip():
            missing.append(folder)
    assert not missing, f"Directories missing a non-empty README.md: {missing}"


def test_glossary_and_plain_vocabulary_vale_rule_exist():
    """Keep docs/glossary.md and the Vale plain-vocabulary rule wired together."""
    glossary = REPO_ROOT / "docs" / "glossary.md"
    assert glossary.is_file(), "docs/glossary.md is missing"
    text = glossary.read_text(encoding="utf-8").lower()
    for term in (
        "delivery reconciler",
        "review-wake",
        "head task",
        "role pool",
        "slot",
    ):
        assert f"## {term}" in text, f"docs/glossary.md must define '{term}'"

    vale_rule = REPO_ROOT / ".vale" / "styles" / "Quality" / "PlainVocabulary.yml"
    assert vale_rule.is_file(), "Vale Quality/PlainVocabulary.yml rule is missing"
    vale_ini = (REPO_ROOT / ".vale.ini").read_text(encoding="utf-8")
    assert "Quality.PlainVocabulary" in vale_ini


# Matches [tool.pylint.format] max-module-lines = 500 in pyproject.toml so test
# files cannot silently grow past the pylint C0302 cap enforced by CI.
MAX_TEST_MODULE_LINES = 500


def test_test_modules_stay_within_line_limit():
    """Keep every test module within the 500-line pylint cap."""
    oversized = []
    for path in sorted((REPO_ROOT / "tests").rglob("*.py")):
        if "__pycache__" in path.parts or "fixtures" in path.parts:
            continue
        count = len(path.read_text(encoding="utf-8").splitlines())
        if count > MAX_TEST_MODULE_LINES:
            rel = path.relative_to(REPO_ROOT / "tests")
            oversized.append(f"{rel} ({count}/{MAX_TEST_MODULE_LINES})")
    assert not oversized, (
        f"Test modules exceed {MAX_TEST_MODULE_LINES} lines: {oversized}"
    )


# Match review-numbered, review-fixes, and wave-numbered sidecar test filenames
# while allowing legitimate feature tests such as test_sandbox_sync_review.py.
SIDECAR_TEST_NAME = re.compile(r"(?:_review_?\d+|_review_fixes\.py$|^test_wave\d+_)")


def test_test_modules_avoid_review_and_wave_sidecar_names():
    """Reject review-numbered and wave-numbered sidecar test filenames."""
    sidecars = []
    for path in sorted((REPO_ROOT / "tests").rglob("test_*.py")):
        if "__pycache__" in path.parts or "fixtures" in path.parts:
            continue
        if SIDECAR_TEST_NAME.search(path.name):
            sidecars.append(str(path.relative_to(REPO_ROOT / "tests")))
    assert not sidecars, (
        "Add tests to feature-named modules instead of review/wave sidecar files: "
        f"{sidecars}"
    )
