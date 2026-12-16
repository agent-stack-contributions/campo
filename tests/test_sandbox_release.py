"""Verify staged guest execution and release directory resolution."""

import json
import subprocess
from unittest.mock import Mock

import pytest

from control_plane.sandbox import cache, release


def test_guest_entrypoint_uses_the_staged_source(tmp_path):
    source = tmp_path / "staged release"
    package = source / release.PACKAGE_DIR
    package.mkdir(parents=True)
    (package / "__init__.py").touch()
    (package.parent / "__init__.py").touch()
    (package / "guest.py").write_text(
        "import json, sys\n"
        "print(json.dumps([__package__, sys.argv[1:], json.load(sys.stdin)]))\n"
    )
    (package / "forge.py").write_text("def lock():\n    print(__package__)\n")

    def run(*arguments, data=None, check=True):
        return subprocess.run(  # noqa: S603 -- only the helper and fixture code
            release.entrypoint(str(source), *arguments),
            input=data,
            cwd=tmp_path,
            check=check,
            capture_output=True,
            timeout=10,
        )

    expected = release.PACKAGE_DIR.replace("/", ".")
    result = run("guest", "resume", "path with spaces", data=b'{"ports": {}}')
    assert json.loads(result.stdout) == [
        expected,
        ["resume", "path with spaces"],
        {"ports": {}},
    ]
    assert run("lock").stdout.decode().strip() == expected
    assert run("check", "guest").returncode == 0
    assert run("check", "missing", check=False).returncode == 1


def test_digest_inputs_changes_when_a_sandbox_input_changes():
    def read(path):
        return (release.ROOT / path).read_bytes()

    baseline = cache.digest_inputs(read)
    modified = cache.digest_inputs(
        lambda path: (
            read(path) + b"\n" if path == cache.PAPERCLIP_CLI_INPUT else read(path)
        )
    )
    assert modified != baseline


def test_revision_directory_resolves_package_dir_and_rejects_missing(monkeypatch):
    from control_plane.sandbox import vm

    monkeypatch.setattr(release, "commit_sha", lambda rev: rev)
    monkeypatch.setattr(
        vm,
        "command",
        Mock(return_value=f"{release.PACKAGE_DIR}/paperclip_cli.py\n".encode()),
    )
    assert release.revision_directory("a" * 40, "paperclip_cli") == release.PACKAGE_DIR
    monkeypatch.setattr(vm, "command", Mock(return_value=b""))
    with pytest.raises(FileNotFoundError, match="missing from Campo revision"):
        release.revision_directory("a" * 40, "paperclip_cli")
