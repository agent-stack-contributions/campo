"""Tests for PR checklist enforcement, reviewer Lens 4, and repo templates."""

import os
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

from control_plane.review_wake import board, pr_checklist

REPO_ROOT = Path(__file__).resolve().parents[1]


def test_validate_pr_body_accepts_template_bullet_format() -> None:
    body = """
## What this changes

Add a pluggable Git host adapter for GitHub.

## Checklist

- **Existing tools:** Reused control_plane.clients.http.JsonClient instead of adding a new HTTP library.
- **Manual steps:** Export GITHUB_TOKEN in the host environment because tokens stay outside YAML.
- **Checks:** Ran `mise run check` and `pytest -q tests/test_git_provider.py` (74 passed).
"""
    assert pr_checklist.validate_pr_body(body) == []


def test_validate_pr_body_accepts_heading_format() -> None:
    body = """
## Summary

Add connected host deployment mode.

## Platform features and libraries checked

Used Docker Compose and systemd user units directly instead of custom supervision.

## Verification

Ran ruff, mypy, pylint (10/10), and pytest (21 passed).

## What does the operator still have to do by hand, and why?

Install Docker Engine and sign in to model subscriptions outside YAML.
"""
    assert pr_checklist.validate_pr_body(body) == []


def test_validate_pr_body_rejects_empty_and_missing_sections() -> None:
    empty_problems = pr_checklist.validate_pr_body("")
    assert len(empty_problems) == 3

    missing_reuse = """
## Manual steps

None required; this only updates unit tests.

## Verification

Ran pytest -q tests/test_pr_checklist.py (5 passed).
"""
    problems = pr_checklist.validate_pr_body(missing_reuse)
    assert len(problems) == 1
    assert "Existing tools" in problems[0]


def test_validate_pr_body_rejects_unfilled_template_and_short_stubs() -> None:
    template_text = (REPO_ROOT / ".github" / "pull_request_template.md").read_text(
        encoding="utf-8"
    )
    problems = pr_checklist.validate_pr_body(template_text)
    assert len(problems) == 3
    assert all("Unfilled template prompt" in p for p in problems)

    short_stub = """
- **Existing tools:** N/A
- **Manual steps:** None
- **Checks:** ok
"""
    stub_problems = pr_checklist.validate_pr_body(short_stub)
    assert len(stub_problems) == 3
    assert all("too short" in p for p in stub_problems)


def test_main_cli_reads_env_and_sets_exit_code(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("PR_BODY", "Just a short summary without checklist.")
    assert pr_checklist.main() == 1

    monkeypatch.setenv(
        "PR_BODY",
        "- **Existing tools:** Checked PyYAML and Docker Compose.\n"
        "- **Manual steps:** None; this is a pure unit test update.\n"
        "- **Checks:** pytest -q tests/test_pr_checklist.py passed.\n",
    )
    assert pr_checklist.main() == 0


def test_pr_templates_and_reviewer_checklist_stay_in_sync() -> None:
    template_paths = (
        REPO_ROOT / ".github" / "pull_request_template.md",
        REPO_ROOT / ".forgejo" / "pull_request_template.md",
        REPO_ROOT / "examples" / "repository" / ".github" / "pull_request_template.md",
        REPO_ROOT / "examples" / "repository" / ".forgejo" / "pull_request_template.md",
    )
    for path in template_paths:
        text = path.read_text(encoding="utf-8")
        assert "**Existing tools:**" in text, f"{path} missing Existing tools"
        assert "**Manual steps:**" in text, f"{path} missing Manual steps"
        assert "**Checks:**" in text, f"{path} missing Checks"

    assert "4. Reuse before custom code:" in board.REVIEW_CHECKLIST
    assert "open-source libraries" in board.REVIEW_CHECKLIST


def test_starter_workflow_rejects_unfilled_starter_template_and_accepts_filled() -> (
    None
):
    workflow = yaml.safe_load(
        (
            REPO_ROOT
            / "examples"
            / "repository"
            / ".github"
            / "workflows"
            / "pr-checklist.yml"
        ).read_text(encoding="utf-8")
    )
    assert "pull_request" in workflow["on"]
    main_wf = yaml.safe_load(
        (REPO_ROOT / ".github" / "workflows" / "pr-checklist.yml").read_text(
            encoding="utf-8"
        )
    )
    checkout = main_wf["jobs"]["pr-checklist"]["steps"][0]
    assert checkout["with"]["ref"] == "${{ github.base_ref }}"
    run_script = workflow["jobs"]["pr-checklist"]["steps"][0]["run"]
    starter_template = (
        REPO_ROOT / "examples" / "repository" / ".github" / "pull_request_template.md"
    ).read_text(encoding="utf-8")

    # Extract the inline Python block between `<<'PY'` and `PY` and run it directly.
    py_code = run_script.split("<<'PY'\n", 1)[1].rsplit("\nPY", 1)[0]

    unfilled = subprocess.run(  # noqa: S603 -- runs repo starter workflow script
        [sys.executable, "-c", py_code],
        env={**os.environ, "PR_BODY": starter_template},
        capture_output=True,
        text=True,
        check=False,
    )
    assert unfilled.returncode == 1
    assert "Unfilled template prompt in `Existing tools`" in unfilled.stderr
    assert "Unfilled template prompt in `Manual steps`" in unfilled.stderr
    assert "Unfilled template prompt in `Checks`" in unfilled.stderr

    filled = subprocess.run(  # noqa: S603 -- runs repo starter workflow script
        [sys.executable, "-c", py_code],
        env={
            **os.environ,
            "PR_BODY": (
                "- **Existing tools:** Checked PyYAML and GitHub Actions.\n"
                "- **Manual steps:** None for this test change.\n"
                "- **Checks:** Ran pytest -q (all 10 tests passed).\n"
            ),
        },
        capture_output=True,
        text=True,
        check=False,
    )
    assert filled.returncode == 0
    assert "PR checklist OK." in filled.stdout
