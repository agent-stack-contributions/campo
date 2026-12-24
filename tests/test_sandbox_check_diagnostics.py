"""Diagnostics steps in the offline check workflow."""

import json
import shutil
import subprocess
from pathlib import Path
from typing import Any, cast

import pytest
import yaml

WORKFLOW = Path(".forgejo/workflows/check.yml")


def document() -> dict[Any, Any]:
    return cast("dict[Any, Any]", yaml.safe_load(WORKFLOW.read_text()))


def jobs() -> dict[Any, Any]:
    return cast("dict[Any, Any]", document()["jobs"])


def steps(job: str) -> list[dict[Any, Any]]:
    return cast("list[dict[Any, Any]]", jobs()[job]["steps"])


def diagnostics_script(step_id: str) -> str:
    step = next(step for step in steps("execute") if step.get("id") == step_id)
    return str(step["run"])


def run_diagnostics(tmp_path: Path, step_id: str, files: dict[str, str]) -> str:
    """Run one diagnostics step against fixture report files on $CACHE."""
    for name, body in files.items():
        (tmp_path / name).write_text(body)
    script = tmp_path / f"{step_id}.sh"
    script.write_text(diagnostics_script(step_id))
    result = subprocess.run(  # noqa: S603
        ["/bin/bash", str(script)],
        env={"PATH": "/usr/local/bin:/usr/bin:/bin", "CACHE": str(tmp_path)},
        check=True,
        capture_output=True,
        text=True,
    )
    return result.stdout


def test_execute_prints_diagnostics_only_when_the_check_is_red():
    check = next(
        step for step in steps("execute") if step.get("id") == "check-diagnostics"
    )
    docs = next(
        step for step in steps("execute") if step.get("id") == "docs-diagnostics"
    )
    assert check["if"] == "steps.check.outputs.exit == '1'"
    assert docs["if"] == "steps.docs.outputs.exit == '1'"
    # A diagnostics crash must not skip `publish` or the other check, so both
    # steps keep going even when they fail.
    assert check["continue-on-error"] is True
    assert docs["continue-on-error"] is True
    assert '"$CACHE/report.json"' in check["run"]
    assert '"$CACHE/docs.json"' in docs["run"]
    assert "secrets" not in check["run"] + docs["run"]
    # The diagnostics run inside `execute`, before `publish` clears the volume.
    assert steps("execute").index(check) < steps("execute").index(
        next(step for step in steps("execute") if step.get("id") == "docs")
    )


@pytest.mark.skipif(shutil.which("bash") is None, reason="bash is not installed")
def test_check_diagnostics_prints_failing_and_stale_tests(tmp_path):
    report = json.dumps(
        {
            "unlisted_failures": ["tests/test_a.py::test_x", "tests/test_b.py::test_y"],
            "stale_entries": ["tests/test_old.py::test_z"],
            "results": {"tests/test_a.py::test_x": "fail"},
        }
    )
    out = run_diagnostics(tmp_path, "check-diagnostics", {"report.json": report})
    assert "tests/test_a.py::test_x" in out
    assert "tests/test_b.py::test_y" in out
    assert "tests/test_old.py::test_z" in out


@pytest.mark.skipif(shutil.which("bash") is None, reason="bash is not installed")
def test_check_diagnostics_never_fails_on_a_missing_or_unusable_report(tmp_path):
    assert "missing or unusable" in run_diagnostics(tmp_path, "check-diagnostics", {})
    assert "missing or unusable" in run_diagnostics(
        tmp_path, "check-diagnostics", {"report.json": "{not json"}
    )


@pytest.mark.skipif(shutil.which("bash") is None, reason="bash is not installed")
def test_check_diagnostics_sanitizes_and_caps_the_list(tmp_path):
    names = [f"tests/test_{i}.py::test_{i}" for i in range(25)]
    names[0] = "tests/test_0.py::test_0\ninjected line\r\x1b[31m"
    report = json.dumps(
        {"unlisted_failures": names, "stale_entries": [], "results": {}}
    )
    out = run_diagnostics(tmp_path, "check-diagnostics", {"report.json": report})
    assert "injected line" in out
    assert "\x1b" not in out
    assert "  tests/test_0.py::test_0 injected line" in out
    assert "... and 5 more" in out
    assert "tests/test_24.py::test_24" not in out
    assert all(len(line) <= 122 for line in out.splitlines())


@pytest.mark.skipif(shutil.which("bash") is None, reason="bash is not installed")
def test_docs_diagnostics_prints_only_error_rule_file_and_line(tmp_path):
    docs = json.dumps(
        {
            "alerts": [
                {
                    "path": "docs/a.md",
                    "line": 12,
                    "check": "plain-english.Acronyms",
                    "severity": "error",
                    "message": "DO-NOT-PRINT-FREE-TEXT",
                },
                {
                    "path": "docs/b.md",
                    "line": 3,
                    "check": "other.Rule",
                    "severity": "warning",
                    "message": "DO-NOT-PRINT-FREE-TEXT",
                },
            ]
        }
    )
    out = run_diagnostics(tmp_path, "docs-diagnostics", {"docs.json": docs})
    assert "docs/a.md:12: plain-english.Acronyms" in out
    assert "docs/b.md" not in out
    assert "DO-NOT-PRINT-FREE-TEXT" not in out


@pytest.mark.skipif(shutil.which("bash") is None, reason="bash is not installed")
def test_docs_diagnostics_never_fails_on_a_missing_or_unusable_report(tmp_path):
    assert "missing or unusable" in run_diagnostics(tmp_path, "docs-diagnostics", {})
    assert "no error-level alerts" in run_diagnostics(
        tmp_path,
        "docs-diagnostics",
        {"docs.json": json.dumps({"alerts": [{"severity": "warning"}]})},
    )


@pytest.mark.skipif(shutil.which("bash") is None, reason="bash is not installed")
def test_docs_diagnostics_treats_non_list_alerts_as_unusable(tmp_path):
    for alerts in (None, 42, "error"):
        out = run_diagnostics(
            tmp_path, "docs-diagnostics", {"docs.json": json.dumps({"alerts": alerts})}
        )
        assert "missing or unusable" in out


@pytest.mark.skipif(shutil.which("bash") is None, reason="bash is not installed")
def test_docs_diagnostics_handles_unencodable_characters(tmp_path):
    docs = json.dumps(
        {
            "alerts": [
                {
                    "path": "docs/\ud800.md",
                    "line": 4,
                    "check": "plain-english.Acronyms",
                    "severity": "error",
                    "message": "free text must not print",
                }
            ]
        }
    )
    out = run_diagnostics(tmp_path, "docs-diagnostics", {"docs.json": docs})
    assert "docs/" in out
    assert "plain-english.Acronyms" in out
    assert "free text must not print" not in out


@pytest.mark.skipif(shutil.which("bash") is None, reason="bash is not installed")
def test_check_diagnostics_handles_unencodable_characters(tmp_path):
    report = json.dumps({"unlisted_failures": ["tests/test_\ud800.py::test_x"]})
    out = run_diagnostics(tmp_path, "check-diagnostics", {"report.json": report})
    assert "tests/" in out
    assert "test_x" in out


@pytest.mark.skipif(shutil.which("bash") is None, reason="bash is not installed")
def test_check_diagnostics_cap_is_per_section(tmp_path):
    report = json.dumps(
        {
            "unlisted_failures": [
                f"tests/unlisted_{i}.py::test_{i}" for i in range(25)
            ],
            "stale_entries": [f"tests/stale_{i}.py::test_{i}" for i in range(25)],
        }
    )
    out = run_diagnostics(tmp_path, "check-diagnostics", {"report.json": report})
    assert out.count("... and 5 more") == 2
    assert "tests/unlisted_19.py::test_19" in out
    assert "tests/stale_19.py::test_19" in out
    assert "tests/unlisted_24.py::test_24" not in out
    assert "tests/stale_24.py::test_24" not in out
