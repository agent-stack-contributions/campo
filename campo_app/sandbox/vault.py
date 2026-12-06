"""Export the team's notes to a new folder on the host."""

import shutil
import tarfile
from pathlib import Path
from typing import BinaryIO


def extract(archive: BinaryIO, destination: Path) -> None:
    destination.mkdir(mode=0o700)
    try:
        with tarfile.open(fileobj=archive, mode="r|") as notes:
            for entry in notes:
                relative = Path(entry.name)
                # The guest can write the archive contents. Allow only files
                # and directories below the new export folder.
                if (
                    relative.is_absolute()
                    or ".." in relative.parts
                    or not (entry.isfile() or entry.isdir())
                ):
                    raise ValueError(f"Unsafe vault entry: {entry.name!r}")
                # Desktop settings can load plugins or carry machine-specific
                # state. A portable vault opens with the reader's own settings.
                if ".obsidian" in relative.parts:
                    continue
                target = destination / relative
                if entry.isdir():
                    target.mkdir(mode=0o700, parents=True, exist_ok=True)
                    continue
                source = notes.extractfile(entry)
                if source is None:
                    raise ValueError(f"Cannot read vault entry: {entry.name!r}")
                target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
                with source, target.open("xb") as output:
                    target.chmod(0o600)
                    shutil.copyfileobj(source, output)
    except (OSError, ValueError, tarfile.TarError):
        shutil.rmtree(destination)
        raise
