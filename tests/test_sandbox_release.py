"""Verify that installed guests and prepared inputs survive the package move."""

import json
import subprocess

import pytest

from control_plane.sandbox import cache, release


@pytest.mark.parametrize(
    "layout", [release.LEGACY_DIR, release.PREVIOUS_DIR, release.PACKAGE_DIR]
)
def test_guest_entrypoint_uses_the_staged_source(tmp_path, layout):
    source = tmp_path / "staged release"
    package = source / layout
    package.mkdir(parents=True)
    (package / "__init__.py").touch()
    if "/" in layout:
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

    name = layout.replace("/", ".")
    result = run("guest", "resume", "path with spaces", data=b'{"ports": {}}')
    assert json.loads(result.stdout) == [
        name,
        ["resume", "path with spaces"],
        {"ports": {}},
    ]
    assert run("lock").stdout.decode().strip() == name
    assert run("check", "guest").returncode == 0
    assert run("check", "missing", check=False).returncode == 1


@pytest.mark.parametrize("legacy_patch_inputs", [False, True])
def test_package_move_preserves_prepared_input_digest(legacy_patch_inputs):
    original = b"def helper():\n    from sandbox.install import ROOT, run\n"
    moved = original.replace(b"from sandbox.", b"from control_plane.sandbox.")
    files = {"sandbox/paperclip_cli.py": original, cache.PAPERCLIP_CLI_INPUT: moved}

    def read(path):
        if legacy_patch_inputs and path in cache.PATCH_SERIES:
            raise FileNotFoundError(path)
        return files[path] if path in files else (release.ROOT / path).read_bytes()

    previous = cache.digest_inputs(
        read,
        sandbox_directory=release.LEGACY_DIR,
        legacy_patch_inputs=legacy_patch_inputs,
    )
    assert (
        cache.digest_inputs(read, legacy_patch_inputs=legacy_patch_inputs) == previous
    )
    files[cache.PAPERCLIP_CLI_INPUT] += b"    run(str(ROOT))\n"
    assert (
        cache.digest_inputs(read, legacy_patch_inputs=legacy_patch_inputs) != previous
    )


@pytest.mark.parametrize(
    "layout", [release.PACKAGE_DIR, release.PREVIOUS_DIR, release.LEGACY_DIR]
)
def test_revision_directory_resolves_all_package_layouts(monkeypatch, layout):
    from control_plane.sandbox import vm

    monkeypatch.setattr(release, "commit_sha", lambda rev: rev)
    monkeypatch.setattr(
        vm,
        "command",
        lambda _args, capture=True: f"{layout}/paperclip_cli.py\n".encode(),
    )
    assert release.revision_directory("a" * 40, "paperclip_cli") == layout
