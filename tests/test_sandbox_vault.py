"""Verify that notes are portable without trusting archive paths or metadata."""

import io
import tarfile

import pytest

from campo_app.sandbox import vault


def test_vault_keeps_notes_and_excludes_desktop_settings(tmp_path):
    output = io.BytesIO()
    with tarfile.open(fileobj=output, mode="w") as archive:
        for name in ("notes/Decision.md", ".obsidian/community-plugins.json"):
            note = tarfile.TarInfo(name)
            content = b"[[Index]]\n"
            note.size = len(content)
            archive.addfile(note, io.BytesIO(content))
    output.seek(0)
    copy = tmp_path / "vault"
    vault.extract(output, copy)
    assert (copy / "notes/Decision.md").read_text() == "[[Index]]\n"
    assert not (copy / ".obsidian").exists()
    assert (copy / "notes/Decision.md").stat().st_mode & 0o777 == 0o600


@pytest.mark.parametrize(
    ("name", "entry_type"),
    [
        ("../outside.md", tarfile.REGTYPE),
        ("/absolute.md", tarfile.REGTYPE),
        ("shortcut.md", tarfile.SYMTYPE),
        ("linked.md", tarfile.LNKTYPE),
    ],
)
def test_unsafe_archive_leaves_no_export(tmp_path, name, entry_type):
    output = io.BytesIO()
    with tarfile.open(fileobj=output, mode="w") as archive:
        archive.addfile(tarfile.TarInfo("Index.md"))
        member = tarfile.TarInfo(name)
        member.type = entry_type
        member.linkname = "Index.md"
        archive.addfile(member)
    output.seek(0)
    copy = tmp_path / "vault"
    with pytest.raises(ValueError, match="Unsafe vault entry"):
        vault.extract(output, copy)
    assert not copy.exists()
    assert not (tmp_path / "outside.md").exists()
