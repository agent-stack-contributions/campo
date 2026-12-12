"""Real execution tests for `campo-check project`."""

import hashlib
import json
import subprocess
import zipfile
from importlib.machinery import SourceFileLoader
from importlib.util import module_from_spec, spec_from_loader
from pathlib import Path

import pytest

from tests import test_check_image as check_image_tests

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "qualification/check/campo-check"


def _load_check():
    loader = SourceFileLoader("campo_check_project", str(SCRIPT))
    spec = spec_from_loader("campo_check_project", loader)
    assert spec is not None
    module = module_from_spec(spec)
    loader.exec_module(module)
    return module


check = _load_check()


def _git(cwd: Path, *args: str) -> None:
    subprocess.run(  # noqa: S603 -- pinned local git test fixture
        ["git", *args],  # noqa: S607
        cwd=cwd,
        check=True,
        capture_output=True,
    )


def _make_wheel(wheels: Path, name: str = "demo_pkg", version: str = "0.1.0") -> str:
    """Write a minimal valid pure-Python wheel and return its sha256 hex digest."""
    wheels.mkdir(parents=True, exist_ok=True)
    wheel = wheels / f"{name}-{version}-py3-none-any.whl"
    dist_info = f"{name}-{version}.dist-info"
    with zipfile.ZipFile(wheel, "w") as archive:
        archive.writestr(f"{name}/__init__.py", "VALUE = 42\n")
        archive.writestr(
            f"{dist_info}/METADATA",
            f"Metadata-Version: 2.1\nName: {name}\nVersion: {version}\n",
        )
        archive.writestr(
            f"{dist_info}/WHEEL",
            "Wheel-Version: 1.0\nGenerator: test\nRoot-Is-Purelib: true\nTag: py3-none-any\n",
        )
        archive.writestr(f"{dist_info}/RECORD", "")
    return hashlib.sha256(wheel.read_bytes()).hexdigest()


def _make_project_repo(tmp_path: Path, lock_text: str | None) -> Path:
    repo = tmp_path / "project"
    repo.mkdir()
    if lock_text is not None:
        (repo / "requirements.lock").write_text(lock_text)
    (repo / "check_me.py").write_text("import demo_pkg\nassert demo_pkg.VALUE == 42\n")
    _git(repo, "init", "-q")
    _git(repo, "add", ".")
    _git(
        repo,
        "-c",
        "user.name=Test",
        "-c",
        "user.email=test@example.test",
        "commit",
        "-qm",
        "initial",
    )
    return repo


def test_project_exits_3_when_command_is_empty(tmp_path):
    wheels = tmp_path / "wheels"
    digest = _make_wheel(wheels)
    repo = _make_project_repo(tmp_path, f"demo-pkg==0.1.0 --hash=sha256:{digest}\n")
    code = check.main(
        [
            "project",
            "HEAD",
            "--source",
            str(repo),
            "--command",
            "   ",
            "--lock",
            "requirements.lock",
            "--wheels",
            str(wheels),
            "--output",
            str(tmp_path / "report.json"),
        ]
    )
    assert code == 3


def test_project_exits_3_when_wheel_cache_is_empty(tmp_path):
    wheels = tmp_path / "wheels"
    wheels.mkdir()
    repo = _make_project_repo(
        tmp_path, "demo-pkg==0.1.0 --hash=sha256:" + "0" * 64 + "\n"
    )
    code = check.main(
        [
            "project",
            "HEAD",
            "--source",
            str(repo),
            "--command",
            "python check_me.py",
            "--lock",
            "requirements.lock",
            "--wheels",
            str(wheels),
            "--output",
            str(tmp_path / "report.json"),
        ]
    )
    assert code == 3


def test_project_exits_3_when_lock_is_missing(tmp_path):
    wheels = tmp_path / "wheels"
    _make_wheel(wheels)
    repo = _make_project_repo(tmp_path, lock_text=None)
    code = check.main(
        [
            "project",
            "HEAD",
            "--source",
            str(repo),
            "--command",
            "python check_me.py",
            "--lock",
            "requirements.lock",
            "--wheels",
            str(wheels),
            "--output",
            str(tmp_path / "report.json"),
        ]
    )
    assert code == 3


def test_project_is_red_when_locked_install_fails(tmp_path):
    wheels = tmp_path / "wheels"
    _make_wheel(wheels)
    bad_hash = "0" * 64
    repo = _make_project_repo(tmp_path, f"demo-pkg==0.1.0 --hash=sha256:{bad_hash}\n")
    report = tmp_path / "install-fail.json"
    code = check.main(
        [
            "project",
            "HEAD",
            "--source",
            str(repo),
            "--command",
            "python check_me.py",
            "--lock",
            "requirements.lock",
            "--wheels",
            str(wheels),
            "--output",
            str(report),
        ]
    )
    assert code == 1
    data = json.loads(report.read_text())
    assert data["mode"] == "project"
    assert data["results"] == {"install": "fail"}
    assert data["unlisted_failures"] == ["install"]


def test_project_installs_locked_wheel_and_reports_green_and_red(tmp_path):
    wheels = tmp_path / "wheels"
    digest = _make_wheel(wheels)
    repo = _make_project_repo(tmp_path, f"demo-pkg==0.1.0 --hash=sha256:{digest}\n")

    green = tmp_path / "green.json"
    assert (
        check.main(
            [
                "project",
                "HEAD",
                "--source",
                str(repo),
                "--command",
                "python check_me.py",
                "--lock",
                "requirements.lock",
                "--wheels",
                str(wheels),
                "--output",
                str(green),
            ]
        )
        == 0
    )
    green_data = json.loads(green.read_text())
    assert green_data["results"] == {"check": "pass", "install": "pass"}
    assert green_data["unlisted_failures"] == []

    red = tmp_path / "red.json"
    assert (
        check.main(
            [
                "project",
                "HEAD",
                "--source",
                str(repo),
                "--command",
                "python -c 'import demo_pkg; raise SystemExit(1)'",
                "--lock",
                "requirements.lock",
                "--wheels",
                str(wheels),
                "--output",
                str(red),
            ]
        )
        == 1
    )
    red_data = json.loads(red.read_text())
    assert red_data["results"] == {"check": "fail", "install": "pass"}
    assert red_data["unlisted_failures"] == ["check"]


def test_run_checks_pin_in_exported_commit_for_bare_repo(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Forgejo Actions passes a bare repository to `campo-check run`."""
    prefix = check_image_tests.make_prefix(tmp_path)
    repo = check_image_tests.make_repo(tmp_path, prefix, check_image_tests.PASSING)
    bare = tmp_path / "bare.git"
    _git(tmp_path, "clone", "--bare", str(repo), str(bare))

    report = tmp_path / "bare-report.json"
    code = check.main(
        [
            "--prefix",
            str(prefix),
            "run",
            "HEAD",
            "--source",
            str(bare),
            "--output",
            str(report),
        ]
    )
    assert code == 0
    assert json.loads(report.read_text())["unlisted_failures"] == []

    # A bare repo without the Campo pin still exits 3 with the project hint.
    unpinned = _make_project_repo(tmp_path, None)
    bare_unpinned = tmp_path / "unpinned.git"
    _git(tmp_path, "clone", "--bare", str(unpinned), str(bare_unpinned))
    capsys.readouterr()
    code_unpinned = check.main(
        [
            "--prefix",
            str(prefix),
            "run",
            "HEAD",
            "--source",
            str(bare_unpinned),
            "--output",
            str(tmp_path / "unpinned.json"),
        ]
    )
    assert code_unpinned == 3
    assert "has no Campo pin" in capsys.readouterr().err


def test_clean_env_pins_offline_mise_data_dir(tmp_path: Path) -> None:
    """Offline pre-commit hooks use the image's pre-installed mise tools."""
    env = check.clean_env(tmp_path / "prefix", tmp_path / "scratch", tmp_path / "clone")
    assert env["MISE_DATA_DIR"] == str(tmp_path / "prefix" / "mise")
    assert env["MISE_OFFLINE"] == "1"
