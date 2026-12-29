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


def contract() -> configparser.SectionProxy:
    document = configparser.ConfigParser()
    document.read(REPO_ROOT / ".importlinter", encoding="utf-8")
    return document[CONTRACT]


@pytest.mark.parametrize("field", ["protected_modules", "allowed_importers"])
def test_the_contract_lists_match_the_protected_list(field):
    assert set(contract()[field].split()) == inside_only_modules()


def test_each_listed_name_covers_one_module_only():
    # Without as_packages = False a listed package would also cover every
    # protected file inside it. See the "listed package" case below.
    assert contract()["as_packages"] == "False"
    for field in ("protected_modules", "allowed_importers"):
        for name in contract()[field].split():
            path = REPO_ROOT.joinpath(*name.split("."))
            assert path.with_suffix(".py").is_file(), name
            assert not path.is_dir(), f"{name} is a package; list its modules"


ROUTER = "from control_plane.routing import router\n"
DOCTOR_MODELS = "from control_plane.sandbox import doctor_models\n"


@pytest.mark.parametrize(
    ("moves", "writes", "importer"),
    [
        # A new file is protected, and nobody has to add it to the contract.
        pytest.param({}, {"host/new_module.py": ROUTER}, "host.new_module", id="new"),
        # An import inside a function counts too.
        pytest.param(
            {},
            {
                "sandbox/update_protected.py": (
                    "\n\ndef late():\n    from control_plane.sandbox import doctor\n"
                )
            },
            "sandbox.update_protected",
            id="in-function",
        ),
        # A listed module turns into a package, and a protected file beside its
        # code imports inside-only code. With import-linter's default
        # (as_packages = True) the new file counts as part of the listed package
        # and the contract stays KEPT.
        pytest.param(
            {"sandbox/doctor.py": "sandbox/doctor/__init__.py"},
            {"sandbox/doctor/result.py": DOCTOR_MODELS},
            "sandbox.doctor.result",
            id="protected-sibling-in-listed-package",
        ),
        # A new file in a new package is protected too.
        pytest.param(
            {},
            {
                "sandbox/new_package/__init__.py": "",
                "sandbox/new_package/main.py": ROUTER,
            },
            "sandbox.new_package.main",
            id="new-package-file",
        ),
        # So is a package's __init__.py.
        pytest.param(
            {},
            {"sandbox/new_package/__init__.py": DOCTOR_MODELS},
            "sandbox.new_package",
            id="package-init",
        ),
    ],
)
def test_a_forbidden_import_fails_the_contract(tmp_path, moves, writes, importer):
    shutil.copytree(
        REPO_ROOT / "control_plane",
        tmp_path / "control_plane",
        ignore=shutil.ignore_patterns("__pycache__"),
    )
    config = shutil.copy(REPO_ROOT / ".importlinter", tmp_path)
    package = tmp_path / "control_plane"
    for old, new in moves.items():
        (package / new).parent.mkdir(parents=True, exist_ok=True)
        (package / old).rename(package / new)
    for name, statement in writes.items():
        (package / name).parent.mkdir(parents=True, exist_ok=True)
        with (package / name).open("a", encoding="utf-8") as out:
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
    assert f"- control_plane.{importer} -> " in done.stdout, done.stdout
