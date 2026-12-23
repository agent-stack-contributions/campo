"""No optional skips: each native gate must reject a violation and accept its fix."""

import tomllib

import pytest

from .support import ROOT, GateCase, Workspace, copy_tracked_files

SPDX_TAG = "# SPDX" + "-License-Identifier: "


def code_cases() -> list[GateCase]:
    packages = sorted(ROOT.glob("src/*/__init__.py"))
    directory = str(packages[0].parent.relative_to(ROOT)) if packages else "tests"
    return [
        GateCase(
            "tests/quality_probe.py",
            "print(absent_name)\n",
            "VALUE = 1\n",
            "quality:code",
            "ruff check ",
            "F821",
        ),
        GateCase(
            "tests/quality_probe.py",
            "value: str = 1\n",
            "value: str = 'one'\n",
            "quality:code",
            "mypy ",
            "assignment",
        ),
        GateCase(
            "tests/quality_probe.py",
            "def probe(value):\n"
            + "".join(f"    if value == {n}:\n        return {n}\n" for n in range(11)),
            "def probe(value):\n    return value\n",
            "quality:code",
            "ruff check ",
            "C901",
        ),
        GateCase(
            directory + "/quality_probe.py",
            "".join(f"VALUE_{n} = {n}\n" for n in range(501)),
            "VALUE = 1\n",
            "quality:code",
            "pylint ",
            "too-many-lines",
        ),
    ]


def document_cases() -> list[GateCase]:
    return [
        GateCase(
            "docs/quality-probe.md",
            "# Probe\n\nThe file was written.\n",
            "# Probe\n\nRead the file.\n",
            "quality:docs",
            "vale ",
            "Passive",
        ),
        GateCase(
            "docs/quality-probe.md",
            "#Probe\n",
            "# Probe\n",
            "quality:docs",
            "markdownlint-cli2 --config .markdownlint-cli2.jsonc",
            "MD018",
        ),
        GateCase(
            "docs/quality-probe.md",
            "# Probe\n\n[Read](missing-page.md)\n",
            "# Probe\n\n[Read](../README.md)\n",
            "quality:docs",
            "lychee ",
            "missing-page.md",
        ),
    ]


def supply_chain_cases() -> list[GateCase]:
    workflow = (
        'name: Probe\n"on": push\npermissions:\n  contents: read\njobs:\n'
        "  probe:\n    runs-on: ubuntu-24.04\n    timeout-minutes: 2\n"
        '    steps:\n      - run: echo "${{ github.event.pull_request.title }}"\n'
    )
    return [
        GateCase(
            ".github/workflows/quality-probe.yml",
            workflow,
            workflow.replace("${{ github.event.pull_request.title }}", "safe"),
            "quality:security",
            "zizmor ",
            "template-injection",
        ),
        GateCase(
            ".github/workflows/quality-probe.yml",
            workflow.replace(
                '"on": push',
                '"on": {workflow_run: {workflows: [Probe], types: [completed]}}',
            ).replace("${{ github.event.pull_request.title }}", "safe"),
            workflow.replace("${{ github.event.pull_request.title }}", "safe"),
            "quality:security",
            "zizmor ",
            "dangerous-triggers",
        ),
        GateCase(
            "quality_probe.py",
            SPDX_TAG + "LicenseRef-Missing\n",
            SPDX_TAG + "Apache-2.0\n",
            "quality:security",
            "reuse ",
            "LicenseRef-Missing",
        ),
    ]


def metadata_cases() -> list[GateCase]:
    path = ".github/workflows/owner-review-handoff.yml"
    original = (ROOT / path).read_text()
    checkout = (
        "      - uses: actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1 # v7.0.1\n"
        "        with:\n          ref: ${{ github.event.workflow_run.head_sha }}\n"
        "          persist-credentials: false\n"
    )
    return [
        GateCase(
            path,
            original + checkout,
            original,
            "quality:security",
            "check-jsonschema --schemafile ",
            "too long",
        ),
        GateCase(
            path,
            original.replace("actions: write", "actions: write\n      contents: write"),
            original,
            "quality:security",
            "check-jsonschema --schemafile ",
            "was expected",
        ),
    ]


@pytest.mark.parametrize(
    "case",
    code_cases() + document_cases() + supply_chain_cases() + metadata_cases(),
    ids=[
        "undefined-name",
        "strict-types",
        "complexity",
        "module-size",
        "plain-English",
        "markdown",
        "local-link",
        "workflow-injection",
        "privileged-trigger",
        "license-text",
        "metadata-checkout",
        "metadata-permissions",
    ],
)
def test_configured_gate_rejects_then_accepts(
    workspace: Workspace, case: GateCase
) -> None:
    workspace.pair(case)


def test_architecture_boundary(workspace: Workspace) -> None:
    config = tomllib.loads((ROOT / "qualification/quality/cases.toml").read_text())
    path = workspace.root / config["architecture_path"]
    original = path.read_text() if path.exists() else ""
    workspace.pair(
        GateCase(
            path=config["architecture_path"],
            bad=original + config["architecture_bad"],
            good=original + config["architecture_good"],
            task="quality:architecture",
            prefix=config["architecture_prefix"],
            diagnostic=config["architecture_diagnostic"],
        )
    )


@pytest.mark.parametrize("shadow", ["config", "ignore"])
def test_nested_shadow_cannot_hide_undefined_source(
    workspace: Workspace, shadow: str
) -> None:
    """Run the actual configured scan, not a hand-selected Ruff rule or file."""
    probe = workspace.root / "tests/quality_probe.py"
    if shadow == "config":
        (probe.parent / ".ruff.toml").write_text("[lint]\nselect = []\n")
    else:
        (probe.parent / ".gitignore").write_text("quality_probe.py\n")
    probe.write_text("print(absent_name)\n")
    command = workspace.configured("quality:code", "ruff check ")
    control = command.replace("--no-respect-gitignore ", "")
    if shadow == "config":
        control = control.replace("--config pyproject.toml ", "")
    workspace.record("unguarded_control", workspace.run(control))
    workspace.pair(
        GateCase(
            "tests/quality_probe.py",
            "print(absent_name)\n",
            "VALUE = 1\n",
            "quality:code",
            "ruff check ",
            "F821",
        )
    )


def test_blanket_suppression_is_not_a_fix(workspace: Workspace) -> None:
    workspace.pair(
        GateCase(
            "tests/quality_probe.py",
            "VALUE = 1  # noqa\n",
            "VALUE = 1\n",
            "quality:code",
            "ruff check ",
            "PGH004",
        )
    )


def test_staged_secret(workspace: Workspace) -> None:
    """Generate a useless key only inside temporary Git; retain redacted output."""
    result = workspace.run("ssh-keygen -q -t ed25519 -N '' -f synthetic-key")
    assert result.returncode == 0, result.stderr
    assert workspace.run("git add synthetic-key").returncode == 0
    (workspace.root / "safe.txt").write_text("Synthetic safe probe.\n")
    assert workspace.run("git add safe.txt").returncode == 0
    command = "pre-commit run gitleaks --all-files"
    red = workspace.run(command)
    workspace.record("red", red)
    assert red.returncode != 0
    assert "leaks found: 1" in red.stdout + red.stderr
    assert workspace.run("git rm --cached --force synthetic-key").returncode == 0
    (workspace.root / "synthetic-key").unlink()
    (workspace.root / "synthetic-key.pub").unlink()
    green = workspace.run(command)
    workspace.record("green", green)
    assert green.returncode == 0, green.stdout + green.stderr


def test_native_format_hook(workspace: Workspace) -> None:
    path = workspace.root / "tests/quality_probe.py"
    path.write_text("value=[1,2]\n")
    assert workspace.run("git add tests/quality_probe.py").returncode == 0
    command = "pre-commit run ruff-format --files tests/quality_probe.py"
    red = workspace.run(command)
    workspace.record("red", red)
    assert red.returncode != 0, red.stdout + red.stderr
    assert path.read_text() == "value = [1, 2]\n"
    green = workspace.run(command)
    workspace.record("green", green)
    assert green.returncode == 0, green.stdout + green.stderr


def test_synthetic_probe_paths_are_scanned(workspace: Workspace) -> None:
    """A bad top-level link must be scanned as well as recursive docs links."""
    workspace.pair(
        GateCase(
            "QUALITY-PROBE.md",
            "# Probe\n\n[Read](missing-page.md)\n",
            "# Probe\n\n[Read](README.md)\n",
            "quality:docs",
            "lychee ",
            "missing-page.md",
        )
    )


def test_native_document_format_hook(workspace: Workspace) -> None:
    path = workspace.root / "docs/quality-probe.md"
    path.write_text("# Probe\n\n-   Read the file.\n")
    assert workspace.run("git add docs/quality-probe.md").returncode == 0
    command = "pre-commit run prettier --files docs/quality-probe.md"
    red = workspace.run(command)
    workspace.record("red", red)
    assert red.returncode != 0, red.stdout + red.stderr
    assert path.read_text() == "# Probe\n\n- Read the file.\n"
    green = workspace.run(command)
    workspace.record("green", green)
    assert green.returncode == 0, green.stdout + green.stderr


def test_nested_ignore_cannot_hide_formatting(workspace: Workspace) -> None:
    (workspace.root / "tests/.gitignore").write_text("quality_probe.py\n")
    workspace.pair(
        GateCase(
            "tests/quality_probe.py",
            "VALUE=[1,2]\n",
            "VALUE = [1, 2]\n",
            "quality:code",
            "ruff format ",
            "would be reformatted",
        )
    )


def test_ignored_untracked_material_is_not_copied(workspace: Workspace) -> None:
    (workspace.root / ".env").write_text("synthetic-no-authority\n")
    (workspace.root / "untracked_private_note.txt").write_text(
        "synthetic private note\n"
    )
    assert workspace.run("git add README.md").returncode == 0
    target = workspace.root.parent / "tracked-only"
    copy_tracked_files(workspace.root, target)
    assert (target / "README.md").is_file()
    assert not (target / ".env").exists()
    assert not (target / "untracked_private_note.txt").exists()
