"""`campo-check docs`: Vale on the Markdown of any repository's exact commit (CAM-217)."""

import json
import shutil
import subprocess
from importlib.machinery import SourceFileLoader
from importlib.util import module_from_spec, spec_from_loader
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "qualification/check/campo-check"
STARTER = ROOT / "examples/repository"
SYSTEM_PATH = "/usr/local/bin:/usr/bin:/bin"


def load_entry_point():
    loader = SourceFileLoader("campo_check_docs", str(SCRIPT))
    spec = spec_from_loader("campo_check_docs", loader)
    assert spec is not None
    module = module_from_spec(spec)
    loader.exec_module(module)
    return module


check = load_entry_point()


def git(cwd, *args):
    subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True)  # noqa: S603, S607


def make_prefix(tmp_path, vale=None):
    """A check prefix with the default settings and, optionally, a vale stand-in."""
    prefix = tmp_path / "prefix"
    (prefix / "bin").mkdir(parents=True)
    (prefix / "docs").mkdir()
    shutil.copy(STARTER / ".vale.ini", prefix / "docs/.vale.ini")
    shutil.copytree(STARTER / ".vale", prefix / "docs/.vale")
    if vale is not None:
        tool = prefix / "bin/vale"
        tool.write_text(vale)
        tool.chmod(0o755)
    return prefix


def fake_vale(alerts, code=0, log=None):
    """A vale that prints fixed JSON alerts, exits CODE and records its arguments."""
    record = f'printf "%s\\n" "$@" > "{log}"\n' if log else ""
    return f"#!/bin/sh\n{record}cat <<'EOF'\n{json.dumps(alerts)}\nEOF\nexit {code}\n"


def make_repo(tmp_path, files):
    repo = tmp_path / "repo"
    repo.mkdir()
    for name, body in files.items():
        (repo / name).parent.mkdir(parents=True, exist_ok=True)
        (repo / name).write_text(body)
    git(repo, "init", "-q")
    git(repo, "add", ".")
    git(repo, "-c", "user.name=t", "-c", "user.email=t@e.test", "commit", "-qm", "base")
    return repo


def docs(repo, prefix, out):
    return check.main(
        [
            "--prefix",
            str(prefix),
            "docs",
            "HEAD",
            "--source",
            str(repo),
            "--output",
            str(out),
        ]
    )


def alert(severity, check_name="plain-english.Acronyms"):
    return {"Check": check_name, "Line": 1, "Message": "m", "Severity": severity}


def test_warnings_only_are_green_and_reported(tmp_path):
    log = tmp_path / "args"
    prefix = make_prefix(tmp_path, fake_vale({"README.md": [alert("warning")]}, 0, log))
    repo = make_repo(tmp_path, {"README.md": "# x\n", "docs/a.md": "y\n", "a.txt": "z"})
    assert docs(repo, prefix, tmp_path / "d.json") == 0
    document = json.loads((tmp_path / "d.json").read_text())
    assert document["config"] == "default"
    assert document["files"] == 2
    assert document["counts"] == {"error": 0, "warning": 1, "suggestion": 0}
    arguments = log.read_text().split()
    assert arguments[:2] == ["--config", str(prefix / "docs/.vale.ini")]
    assert "--no-global" in arguments
    assert arguments[-2:] == ["README.md", "docs/a.md"]


def test_the_repository_settings_win_over_the_default(tmp_path):
    log = tmp_path / "args"
    prefix = make_prefix(tmp_path, fake_vale({}, 0, log))
    repo = make_repo(tmp_path, {"README.md": "x\n", ".vale.ini": "[*.md]\n"})
    assert docs(repo, prefix, tmp_path / "d.json") == 0
    assert json.loads((tmp_path / "d.json").read_text())["config"] == "repository"
    assert log.read_text().split()[1].endswith("/repo/.vale.ini")


def test_an_error_level_alert_is_red(tmp_path):
    prefix = make_prefix(tmp_path, fake_vale({"README.md": [alert("error")]}, 1))
    repo = make_repo(tmp_path, {"README.md": "x\n"})
    assert docs(repo, prefix, tmp_path / "d.json") == 1
    assert json.loads((tmp_path / "d.json").read_text())["counts"]["error"] == 1


@pytest.mark.parametrize(
    ("alerts", "code"),
    [
        ({}, 2),  # a Vale runtime error, for example a missing StylesPath
        ({"README.md": [alert("error")]}, 0),  # exit and alerts disagree
        ({}, 1),
    ],
)
def test_no_verdict_from_vale_is_an_unusable_environment(tmp_path, alerts, code):
    prefix = make_prefix(tmp_path, fake_vale(alerts, code))
    repo = make_repo(tmp_path, {"README.md": "x\n"})
    assert docs(repo, prefix, tmp_path / "d.json") == 3
    assert not (tmp_path / "d.json").exists()


def test_missing_vale_or_default_settings_is_unusable(tmp_path):
    prefix = make_prefix(tmp_path)
    repo = make_repo(tmp_path, {"README.md": "x\n"})
    # The check's PATH is the prefix plus the system folders, never the caller's.
    if shutil.which("vale", path=SYSTEM_PATH) is None:
        assert docs(repo, prefix, tmp_path / "d.json") == 3
    shutil.rmtree(prefix / "docs")
    assert docs(repo, prefix, tmp_path / "e.json") == 3


def test_a_repository_without_markdown_is_green_without_running_vale(tmp_path):
    prefix = make_prefix(tmp_path, "#!/bin/sh\nexit 2\n")
    repo = make_repo(tmp_path, {"main.py": "print()\n"})
    assert docs(repo, prefix, tmp_path / "d.json") == 0
    assert json.loads((tmp_path / "d.json").read_text())["files"] == 0


def test_docs_needs_no_campo_layout_or_pin(tmp_path):
    """Unlike `run`, `docs` works on any repository: no mise.toml, pin or tree."""
    prefix = make_prefix(tmp_path, fake_vale({}, 0))
    repo = make_repo(tmp_path, {"README.md": "x\n"})
    assert not (repo / "mise.toml").exists()
    assert not (prefix / "MANIFEST").exists()
    assert docs(repo, prefix, tmp_path / "d.json") == 0


def test_the_default_settings_and_styles_are_image_inputs():
    digests = check.input_digests(ROOT)
    assert "examples/repository/.vale.ini" in digests
    for path in (STARTER / ".vale").rglob("*"):
        if path.is_file():
            assert path.relative_to(ROOT).as_posix() in digests
    dockerfile = (ROOT / "components/build/check.Dockerfile").read_text()
    assert f"/opt/campo-check/{check.DOCS_DEFAULT}" in dockerfile
    assert "COPY examples/repository/.vale /opt/campo-check/docs/.vale" in dockerfile


@pytest.mark.skipif(shutil.which("vale") is None, reason="vale is not installed")
def test_the_real_vale_with_the_default_settings_warns_and_stays_green(tmp_path):
    prefix = make_prefix(tmp_path)
    (prefix / "bin/vale").symlink_to(shutil.which("vale"))
    text = "# Notes\n\nWe leverage the XYZ tool in order to ship.\n"
    repo = make_repo(tmp_path, {"README.md": text})
    assert docs(repo, prefix, tmp_path / "d.json") == 0
    document = json.loads((tmp_path / "d.json").read_text())
    found = {(a["check"], a["severity"]) for a in document["alerts"]}
    assert ("plain-english.Acronyms", "warning") in found
    assert ("plain-english.Glossary", "warning") in found
    assert document["counts"]["error"] == 0


@pytest.mark.skipif(shutil.which("vale") is None, reason="vale is not installed")
def test_the_real_vale_fails_on_a_rule_the_repository_raises(tmp_path):
    prefix = make_prefix(tmp_path)
    (prefix / "bin/vale").symlink_to(shutil.which("vale"))
    repo = make_repo(tmp_path, {"README.md": "# Notes\n\nThe XYZ tool.\n"})
    shutil.copytree(STARTER / ".vale", repo / ".vale")
    ini = (STARTER / ".vale.ini").read_text() + "plain-english.Acronyms = error\n"
    (repo / ".vale.ini").write_text(ini)
    git(repo, "add", ".")
    git(
        repo,
        "-c",
        "user.name=t",
        "-c",
        "user.email=t@e.test",
        "commit",
        "-qm",
        "strict",
    )
    assert docs(repo, prefix, tmp_path / "d.json") == 1
    document = json.loads((tmp_path / "d.json").read_text())
    assert document["config"] == "repository"
    assert document["counts"]["error"] == 1


def test_the_build_context_carries_every_image_input_file():
    """build.sh stages a curated context; a missing input would fail the build."""
    script = (ROOT / "components/build/build.sh").read_text()
    for name in check.INPUTS:
        # The Dockerfile is the build recipe, passed with --file, not copied.
        if name != "components/build/check.Dockerfile":
            assert name in script
    for folder in check.INPUT_DIRS:
        assert f'cp -R "$root/{folder}"' in script
