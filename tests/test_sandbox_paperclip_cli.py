"""Workers can use the Paperclip tools from an offline dependency bundle."""

import os
import stat
import tarfile

import pytest

from control_plane.sandbox import bundle, paperclip_cli


def test_staging_makes_the_extracted_cli_traversable(tmp_path, monkeypatch):
    source = tmp_path / "source"
    cli = source / "node_modules/.bin/paperclipai"
    skill = source / "skills/paperclip/SKILL.md"
    for path in (cli, skill):
        path.parent.mkdir(parents=True)
        path.write_text("fixture\n")
    cli.chmod(0o755)
    skill.chmod(0o644)

    with tarfile.open(tmp_path / "inputs.tar", "w") as archive:
        archive.add(source, arcname=paperclip_cli.NAME)
    inputs = tmp_path / "inputs"
    # This test checks modes, not disk space; CI has a 1 GiB /tmp.
    monkeypatch.setattr(bundle, "check_free_space", lambda *_args: None)
    original_umask = os.umask(0o077)
    try:
        bundle.prepare_inputs(tmp_path, inputs)
    finally:
        os.umask(original_umask)

    archived = inputs / paperclip_cli.NAME
    assert stat.S_IMODE(archived.stat().st_mode) == 0o700
    private = tmp_path / "private"
    private.mkdir()
    paperclip_cli.stage(archived, private)

    assert stat.S_IMODE(inputs.stat().st_mode) == 0o700
    assert stat.S_IMODE(archived.stat().st_mode) == 0o755
    assert stat.S_IMODE((archived / "skills/paperclip").stat().st_mode) == 0o755
    assert (
        stat.S_IMODE((archived / "skills/paperclip/SKILL.md").stat().st_mode) == 0o644
    )
    assert (
        stat.S_IMODE((archived / "node_modules/.bin/paperclipai").stat().st_mode)
        == 0o755
    )
    assert (private / paperclip_cli.NAME).resolve() == archived


def test_build_copies_manifests_from_paperclip_cli_component(tmp_path, monkeypatch):
    from control_plane.sandbox import install

    commands = []
    destination = tmp_path / "cli"

    def fake_run(*args: str) -> None:
        commands.append(args)
        for item in ("node_modules/.bin/paperclipai", "skills/paperclip/SKILL.md"):
            target = destination / item
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text("stub\n")

    monkeypatch.setattr(install, "run", fake_run)
    paperclip_cli.build("paperclip:test", destination)
    for name in ("package.json", "pnpm-lock.yaml", "pnpm-workspace.yaml"):
        assert (destination / name).is_file()
    assert commands
    assert commands[0][0] == "docker"


@pytest.mark.parametrize(
    "change",
    [None, ".built-from", *paperclip_cli.MANIFESTS, *paperclip_cli.TOOL_FILES, "image"],
)
def test_cli_reuses_only_a_complete_build_with_matching_inputs(
    change, tmp_path, monkeypatch
):
    from control_plane.sandbox import install

    destination = tmp_path / "tool"
    commands = []

    def fake_run(*args: str) -> None:
        commands.append(args)
        if "--network=none" not in args:
            for item in paperclip_cli.TOOL_FILES:
                target = destination / item
                target.parent.mkdir(parents=True, exist_ok=True)
                target.touch()

    monkeypatch.setattr(install, "run", fake_run)
    paperclip_cli.build("first-image", destination)
    if change in paperclip_cli.MANIFESTS:
        (destination / change).write_bytes(b"not the pinned manifest")
    elif change not in (None, "image"):
        (destination / change).unlink()
    paperclip_cli.build(
        "new-image" if change == "image" else "first-image", destination
    )
    assert len(commands) == (2 if change is None else 4)


def test_interrupted_cli_check_leaves_no_completion_stamp(tmp_path, monkeypatch):
    from control_plane.sandbox import install

    destination = tmp_path / "tool"
    installs: list[tuple[str, ...]] = []

    def fake_run(*args: str) -> None:
        if "--network=none" in args:
            if len(installs) == 1:
                raise RuntimeError("interrupted")
        else:
            installs.append(args)
            for item in paperclip_cli.TOOL_FILES:
                target = destination / item
                target.parent.mkdir(parents=True, exist_ok=True)
                target.touch()

    monkeypatch.setattr(install, "run", fake_run)
    with pytest.raises(RuntimeError, match="interrupted"):
        paperclip_cli.build("image", destination)
    assert not (destination / ".built-from").exists()
    paperclip_cli.build("image", destination)
    assert len(installs) == 2
