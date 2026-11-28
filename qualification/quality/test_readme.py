"""Exercise each checkout's README policy with real native checker commands."""

import pytest

from .support import ROOT, GateCase, Workspace

README = (ROOT / "README.md").read_text()
STRUCTURE = "node qualification/quality/check-readme.mjs"


def missing_section() -> str:
    return README.replace("## Requirements", "## Other details", 1)


def reordered_sections() -> str:
    return (
        README.replace("## Requirements", "## TEMP", 1)
        .replace("## Installation", "## Requirements", 1)
        .replace("## TEMP", "## Installation", 1)
    )


@pytest.mark.parametrize(
    "bad",
    [
        missing_section(),
        reordered_sections(),
        "<!-- markdownlint-disable MD043 -->\n" + missing_section(),
    ],
    ids=["missing-section", "reordered-sections", "inline-suppression"],
)
def test_readme_structure_rejects_then_accepts(workspace: Workspace, bad: str) -> None:
    workspace.pair(
        GateCase("README.md", bad, README, "quality:docs", STRUCTURE, "MD043")
    )


@pytest.mark.parametrize("shadow", ["config", "ignore"])
def test_readme_shadow_cannot_hide_missing_section(
    workspace: Workspace, shadow: str
) -> None:
    if shadow == "config":
        (workspace.root / ".markdownlint.json").write_text('{"MD043": false}\n')
    else:
        (workspace.root / ".markdownlintignore").write_text("README.md\n")
    workspace.pair(
        GateCase(
            "README.md", missing_section(), README, "quality:docs", STRUCTURE, "MD043"
        )
    )


@pytest.mark.parametrize("path", ["README.md", "docs/quality-probe.md"])
def test_internal_reference_rejects_then_accepts(
    workspace: Workspace, path: str
) -> None:
    original = README if path == "README.md" else "# Probe\n"
    # Build a synthetic identifier so the test source isn't a documentation leak.
    reference = "AGE" + "-999999"
    workspace.pair(
        GateCase(
            path,
            original + "\nRead " + reference + " before use.\n",
            original + "\nRead the documented limits before use.\n",
            "quality:docs",
            "vale ",
            "Quality.InternalReferences",
        )
    )


def test_native_readme_hook_rejects_then_accepts(workspace: Workspace) -> None:
    path = workspace.root / "README.md"
    path.write_text(missing_section())
    command = "pre-commit run readme-structure --all-files"
    red = workspace.run(command)
    workspace.record("red", red)
    assert red.returncode != 0, red.stdout + red.stderr
    assert "MD043" in red.stdout + red.stderr
    path.write_text(README)
    green = workspace.run(command)
    workspace.record("green", green)
    assert green.returncode == 0, green.stdout + green.stderr
