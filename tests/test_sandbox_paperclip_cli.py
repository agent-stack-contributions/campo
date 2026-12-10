"""Workers can use the Paperclip tools from an offline dependency bundle."""

import os
import stat
import tarfile

from control_plane.sandbox import bundle, paperclip_cli


def test_staging_makes_the_extracted_cli_traversable(tmp_path):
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
