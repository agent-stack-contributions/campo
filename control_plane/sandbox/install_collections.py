"""Download pinned Ansible collections and reuse them offline."""

import hashlib
import shutil
import subprocess
import tempfile
import time
from pathlib import Path


def install_collections(galaxy: str) -> None:
    from control_plane.sandbox import install

    # Git pins can change without a release version bump. Keep the archives
    # for repeat builds but never substitute another revision on failure.
    key = hashlib.sha256((install.ROOT / "requirements.yml").read_bytes()).hexdigest()
    archives = install.HOME / "collection-archives" / key
    if archives.is_dir():
        try:
            install_archives(galaxy, archives)
        except subprocess.CalledProcessError:
            shutil.rmtree(archives)
        else:
            return

    archives.parent.mkdir(exist_ok=True, mode=0o700)
    # Galaxy has no download retry flag or distinct exit code for a 503.
    # Allow two brief outages, but surface persistent errors after three tries.
    for delay in (2, 4, None):
        with tempfile.TemporaryDirectory(dir=archives.parent) as stage:
            try:
                # requirements.yml lists every dependency at a pinned Git commit.
                install.run(
                    galaxy,
                    "collection",
                    "download",
                    "--no-deps",
                    "-r",
                    "requirements.yml",
                    "-p",
                    stage,
                )
            except subprocess.CalledProcessError:
                if delay is None:
                    raise
                print(
                    f"Retrying the collection download in {delay} seconds.", flush=True
                )
                time.sleep(delay)
                continue
            install_archives(galaxy, Path(stage))
            Path(stage).rename(archives)
            return


def install_archives(galaxy: str, archives: Path) -> None:
    from control_plane.sandbox import install

    # Galaxy writes relative archive names in its generated requirements file.
    install.run(
        galaxy,
        "collection",
        "install",
        "--offline",
        "--force",
        "-r",
        "requirements.yml",
        cwd=archives,
    )
