"""INT-011 step 1.2: protected modules never import inside-only ones.

The owner reads protected changes before they are applied. If a protected
module imported an inside-only one, unread code would run with it.
"""

import configparser
import shutil
import subprocess
from pathlib import Path

import pytest

from control_plane.sandbox.update_protected import is_protected
from tests.test_lint_gates import lint_imports_command

REPO_ROOT = Path(__file__).resolve().parent.parent
CONTRACT = "importlinter:contract:5"


def inside_only_modules() -> set[str]:
    """The ``control_plane`` modules the protected list calls inside-only."""
    paths = (
        path.relative_to(REPO_ROOT)
        for path in (REPO_ROOT / "control_plane").rglob("*.py")
    )
    return {
        ".".join(path.with_suffix("").parts)
        for path in paths
        if not is_protected(path.as_posix())
    }


@pytest.mark.parametrize("field", ["protected_modules", "allowed_importers"])
def test_the_contract_lists_match_the_protected_list(field):
    document = configparser.ConfigParser()
    document.read(REPO_ROOT / ".importlinter", encoding="utf-8")
    assert set(document[CONTRACT][field].split()) == inside_only_modules()


@pytest.mark.parametrize(
    ("importer", "statement"),
    [
        # A new file is protected, and nobody has to add it to the contract.
        ("host/new_module.py", "from control_plane.routing import router\n"),
        # An import inside a function counts too.
        (
            "sandbox/update_protected.py",
            "\n\ndef late():\n    from control_plane.sandbox import doctor\n",
        ),
    ],
)
def test_a_forbidden_import_fails_the_contract(tmp_path, importer, statement):
    shutil.copytree(
        REPO_ROOT / "control_plane",
        tmp_path / "control_plane",
        ignore=shutil.ignore_patterns("__pycache__"),
    )
    config = shutil.copy(REPO_ROOT / ".importlinter", tmp_path)
    with (tmp_path / "control_plane" / importer).open("a", encoding="utf-8") as out:
        out.write(statement)

    done = subprocess.run(  # noqa: S603 -- fixed lint command, never model input
        lint_imports_command(Path(config)),
        capture_output=True,
        text=True,
        cwd=str(tmp_path),
        # Stops a hung lint-imports; TimeoutExpired then fails the test.
        timeout=600,  # Before changing, time a cold-cache run on the slowest runner.
        check=False,
    )

    assert done.returncode != 0, done.stdout + done.stderr
    assert "protected modules do not import inside-only ones BROKEN" in done.stdout
    assert f"control_plane.{importer[:-3].replace('/', '.')}" in done.stdout
