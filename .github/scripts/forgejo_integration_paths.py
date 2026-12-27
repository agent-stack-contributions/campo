#!/usr/bin/env python3
"""Decide whether a PR must run the live Forgejo integration suite.

The ``native-installation`` job in ``.github/workflows/qualification.yml``
runs on every ``pull_request`` and on ``workflow_dispatch`` so that it
always reports a check on the PR head. This script decides whether the
live (Docker) suite is applicable to a PR: unrelated PRs pass as
not-applicable, applicable PRs run ``tests/forgejo`` and
``tests/test_ansible_integration.py`` with their ``RUN_NATIVE_*``
environments set. The companion ``--check-junit`` mode fails an
applicable run in which any live test was skipped.

Path patterns are evidence-based, each group tracing to a load performed
by the live tests (see TRIGGER_PATTERNS comments and the import-walk
test, which asserts every file the live tests import, transitively,
matches a pattern). Tool pins (``mise.toml``, ``mise.lock``,
``requirements.lock``, ``requirements-dev.txt``, ``requirements.yml``)
are listed: this job installs them and runs the live suite, while the
ordinary ``qualification`` job installs them but never runs the live
suite, so a pin bump needs its own live run. Detection fails closed:
a missing base/head SHA or a failed ``git diff`` is treated as
applicable.
Reuse, checked in this repo and config on 2026-12-27: ``on.pull_request.paths`` would skip the whole workflow so ``native-installation`` would report nothing; no dorny/paths-filter or tj-actions/changed-files action is used here, and a third-party action was not added to a workflow that checks out fork PR code; and pyproject.toml / ``pytest --help`` show no configured skip-fail option or plugin, so ``--junitxml`` skips are checked in Python.
"""

from __future__ import annotations

import argparse
import fnmatch
import os
import subprocess
import sys
import xml.etree.ElementTree as ET
from pathlib import Path

# Evidence for each group:
# - components/git-host/forgejo/**: tests/forgejo/native.py runs
#   forgejo-policy.yml; test_agent_access imports agent-access modules.
# - tests/forgejo/**, tests/test_ansible_integration.py: the live tests.
#   profile_fixture.py and test_forgejo_agent_access*.py are imported by
#   them; tests/conftest.py supplies autouse fixtures for tests/**.
# - deploy/**: test_ansible_integration runs deploy/playbooks
#   deploy+verify, both importing preflight; deploy includes the
#   component role.
# - grafana/hermes deploy trees: other components that test deploys,
#   via the component role's component_provider_dirs.
# - config/catalog/components.yml: Forgejo/Grafana/Hermes image pins
#   read by tests/forgejo/conftest.py and the playbooks.
# - config/catalog/forgejo-runner.yml: Runner URL/hash read by
#   tests/forgejo/runner.py and the workflow fetch step.
# - qualification/ci/forgejo-runner.Dockerfile and
#   native-delivery.fixture.yaml: read by runner.py / test_runner.py.
# - control_plane/**: the live tests import this tree transitively
#   (147 files from the test entry points; an AST import-walk test
#   asserts every one of them matches). The ``campo`` CLI entry point
#   is not imported or executed by the live tests, so it is not listed.
# - ansible.cfg and requirements.yml: read by ansible-playbook /
#   ``mise run setup`` when the live suite runs. The roles_path in
#   ansible.cfg also exposes the vault and zulip role trees, which
#   deploy.yml includes by role name.
# - mise.toml, mise.lock, requirements.lock, requirements-dev.txt:
#   tool pins this job installs before running the live suite.
# - .github/workflows/qualification.yml: the workflow running the suite.
# - .github/scripts/forgejo_integration_paths.py and its test: this
#   detection itself, so a change to it always runs the suite.
TRIGGER_PATTERNS: tuple[str, ...] = (
    "components/git-host/forgejo/**",
    "tests/forgejo/**",
    "tests/test_ansible_integration.py",
    "tests/profile_fixture.py",
    "tests/test_forgejo_agent_access.py",
    "tests/test_forgejo_agent_access_*.py",
    "tests/conftest.py",
    "deploy/**",
    "components/observability/grafana/deploy/**",
    "components/agent-runtime/hermes/deploy/**",
    "components/knowledge/vault/role/**",
    "components/chat/zulip/role/**",
    "config/catalog/components.yml",
    "config/catalog/forgejo-runner.yml",
    "qualification/ci/forgejo-runner.Dockerfile",
    "qualification/ci/native-delivery.fixture.yaml",
    "control_plane/**",
    "ansible.cfg",
    "requirements.yml",
    "requirements.lock",
    "requirements-dev.txt",
    "mise.toml",
    "mise.lock",
    ".github/workflows/qualification.yml",
    ".github/scripts/forgejo_integration_paths.py",
    "tests/test_forgejo_integration_paths.py",
)


def matches(path: str) -> bool:
    """Return True when *path* matches any trigger pattern."""
    return any(fnmatch.fnmatchcase(path, p) for p in TRIGGER_PATTERNS)


def matching_files(files: list[str]) -> list[str]:
    """Return the subset of *files* that require the live suite."""
    return [path for path in files if matches(path)]


def is_applicable(files: list[str]) -> bool:
    """Return True when any changed file requires the live suite."""
    return bool(matching_files(files))


def changed_files(base: str, head: str) -> list[str]:
    """Return files changed between *base* and *head* (three-dot diff)."""
    result = subprocess.run(  # noqa: S603 -- base/head are event SHAs, argv form, no shell
        [  # noqa: S607 -- git from runner PATH, as in tests/forgejo fixtures
            "git",
            "diff",
            "--no-renames",
            "--name-only",
            f"{base}...{head}",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    if result.returncode != 0:
        raise RuntimeError(f"git diff {base}...{head} failed: {result.stderr.strip()}")
    return [line for line in result.stdout.splitlines() if line]


def junit_counts(path: Path) -> tuple[int, int]:
    """Return ``(tests, skipped)`` counts from a pytest junit XML file."""
    root = ET.parse(path).getroot()  # noqa: S314 -- local junit file written by our own pytest run
    tests = 0
    for suite in root.iter("testsuite"):
        tests += int(suite.get("tests", "0"))
    return tests, len(list(root.iter("skipped")))


def check_junit(path: Path) -> int:
    """Return 0 only when *path* reports tests and zero skips."""
    try:
        tests, skipped = junit_counts(path)
    except (OSError, ET.ParseError) as error:
        print(f"Cannot read junit report {path}: {error}", file=sys.stderr)
        return 1
    print(f"junit report {path}: tests={tests} skipped={skipped}")
    if tests == 0:
        print("No tests were collected; refusing to pass an empty run", file=sys.stderr)
        return 1
    if skipped:
        print(
            "Live tests were skipped in an applicable run; a skip fails this job",
            file=sys.stderr,
        )
        return 1
    return 0


def _emit_applicable(applicable: bool, reason: str, matched: list[str]) -> int:
    print(f"Forgejo integration applicable={str(applicable).lower()}: {reason}")
    for path in matched:
        print(f"  matching: {path}")
    output = os.environ.get("GITHUB_OUTPUT")
    if output:
        with open(output, "a", encoding="utf-8") as handle:
            handle.write(f"applicable={str(applicable).lower()}\n")
    return 0


def detect(event_name: str, base: str, head: str) -> int:
    """Decide applicability for *event_name* and emit the job output."""
    if event_name == "workflow_dispatch":
        return _emit_applicable(True, "manual dispatch always runs the suite", [])
    if not base or not head:
        return _emit_applicable(True, "missing base/head SHA; failing closed", [])
    try:
        files = changed_files(base, head)
    except RuntimeError as error:
        print(f"Warning: {error}; failing closed", file=sys.stderr)
        return _emit_applicable(True, "diff failed; failing closed", [])
    matched = matching_files(files)
    if matched:
        return _emit_applicable(
            True, f"{len(matched)} changed file(s) require the live suite", matched
        )
    return _emit_applicable(False, "no Forgejo integration paths changed", [])


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--event-name", default="pull_request")
    parser.add_argument("--base", default="")
    parser.add_argument("--head", default="")
    parser.add_argument(
        "--check-junit",
        type=Path,
        default=None,
        help="fail unless the junit report has tests and zero skips",
    )
    args = parser.parse_args(argv)
    if args.check_junit is not None:
        return check_junit(args.check_junit)
    return detect(args.event_name, args.base, args.head)


if __name__ == "__main__":
    raise SystemExit(main())
